// Bounded workflow validation + M1 preview helper.
//
//   node tests/actions/validation/preview.mjs REPOSITORY .github/workflows/ci.yml
//
// Reuses validate.mjs / graph.mjs / document.mjs / yaml.mjs unchanged and appends
// a deterministic `preview` summary (triggers, aggregated runner pools and jobs
// across the validated workflow graph, local dependency files, local references,
// limits, default permissions ceiling) for Django M1 validation/approval.
// Nothing is executed, fetched, or approved; `executable` is always false.
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { posix as posixPath } from "node:path";
import { isMap, isScalar, isSeq } from "yaml";

import { LIMITS, ValidationSetupError, checkRootSpelling, resolveRepository, validateRepository } from "./graph.mjs";
import { loadChecker } from "./validate.mjs";
import { LIMITS as YAML_LIMITS, deref, guardDocument } from "./yaml.mjs";

function nodeLocation(lineCounter, node) {
  const offset = Array.isArray(node?.range) ? node.range[0] : 0;
  if (lineCounter && typeof lineCounter.linePos === "function") {
    const pos = lineCounter.linePos(offset);
    return { line: pos.line || 1, column: pos.col || 1 };
  }
  return { line: 1, column: 1 };
}

function isEscapingEntry(entry) {
  if (typeof entry !== "string" || entry.length === 0) return true;
  if (entry.startsWith("/") || entry.includes("\\") || entry.includes("\0")) return true;
  const normalized = posixPath.normalize(entry);
  return normalized === ".." || normalized.startsWith("../") || normalized.startsWith("/");
}

const M3_ENABLED_EVENTS = new Set([
  "push",
  "create",
  "delete",
  "pull_request",
  "pull_request_review",
  "issues",
  "issue_comment",
  "release",
  "discussion",
  "discussion_comment",
  "schedule",
  "repository_dispatch",
  "workflow_run",
  "workflow_dispatch",
  "workflow_call",
  "merge_group",
]);

const M3_EVENT_OPTIONS = {
  push: new Set(["branches", "branches-ignore", "tags", "tags-ignore", "paths", "paths-ignore"]),
  pull_request: new Set(["types", "branches", "branches-ignore", "paths", "paths-ignore"]),
  pull_request_review: new Set(["types"]),
  issues: new Set(["types"]),
  issue_comment: new Set(["types"]),
  release: new Set(["types"]),
  discussion: new Set(["types"]),
  discussion_comment: new Set(["types"]),
  repository_dispatch: new Set(["types"]),
  workflow_run: new Set(["workflows", "types", "branches", "branches-ignore"]),
  merge_group: new Set(["types", "branches", "branches-ignore"]),
};

function extractStringList(doc, node) {
  if (!node) return [];
  const val = deref(doc, node);
  if (isScalar(val) && val.value !== null && val.value !== undefined) {
    return [String(val.value)];
  }
  if (!isSeq(val)) return [];
  const out = [];
  for (const item of val.items) {
    const iv = deref(doc, item);
    if (isScalar(iv) && iv.value !== null && iv.value !== undefined) {
      out.push(String(iv.value));
    }
  }
  return out;
}

function extractTriggerConfigs(doc, onVal, file, lineCounter, extraDiagnostics) {
  const configs = {};
  if (isScalar(onVal) && typeof onVal.value === "string" && onVal.value) {
    configs[onVal.value] = {};
    return configs;
  }
  if (isSeq(onVal)) {
    for (const item of onVal.items) {
      const v = deref(doc, item);
      if (isScalar(v) && typeof v.value === "string" && v.value) {
        configs[v.value] = {};
      }
    }
    return configs;
  }
  if (!isMap(onVal)) return configs;

  for (const ev of onVal.items) {
    const evName = isScalar(ev.key) ? String(ev.key.value ?? "") : "";
    if (!evName) continue;
    const evCfg = deref(doc, ev.value);
    if (evName === "schedule") {
      const schedules = [];
      if (isSeq(evCfg)) {
        for (const item of evCfg.items) {
          const entry = deref(doc, item);
          if (!isMap(entry)) continue;
          let cron = "";
          let tz = "UTC";
          for (const field of entry.items) {
            const fk = isScalar(field.key) ? String(field.key.value ?? "") : "";
            const fv = deref(doc, field.value);
            if (fk === "cron" && isScalar(fv) && typeof fv.value === "string") cron = fv.value.trim();
            else if (fk === "timezone" && isScalar(fv) && typeof fv.value === "string") tz = fv.value.trim() || "UTC";
            else if (fk) {
              const loc = nodeLocation(lineCounter, field.key);
              extraDiagnostics.push({
                file,
                line: loc.line,
                column: loc.column,
                path: `on.schedule.${fk}`,
                key: fk,
                kind: "unsupported",
                code: "event-option",
                reason: `schedule option ${fk} is outside the local profile`,
                capability: `event.schedule.${fk}`,
              });
            }
          }
          if (cron) schedules.push({ cron, timezone: tz });
        }
      }
      configs.schedule = { schedules };
      continue;
    }
    const parsed = {};
    if (isMap(evCfg)) {
      const allowedOpts = M3_EVENT_OPTIONS[evName];
      const keys = new Set();
      for (const field of evCfg.items) {
        const fk = isScalar(field.key) ? String(field.key.value ?? "") : "";
        if (!fk) continue;
        keys.add(fk);
        if (M3_ENABLED_EVENTS.has(evName) && evName !== "workflow_dispatch" && evName !== "workflow_call") {
          if (!allowedOpts || !allowedOpts.has(fk)) {
            const loc = nodeLocation(lineCounter, field.key);
            extraDiagnostics.push({
              file,
              line: loc.line,
              column: loc.column,
              path: `on.${evName}.${fk}`,
              key: fk,
              kind: "unsupported",
              code: "event-option",
              reason: `event option ${fk} is outside the local profile`,
              capability: `event.${evName}.${fk}`,
            });
          }
        }
        if (["branches", "branches-ignore", "tags", "tags-ignore", "paths", "paths-ignore", "types", "workflows"].includes(fk)) {
          parsed[fk.replace(/-/g, "_")] = extractStringList(doc, field.value);
        }
      }
      for (const [pos, neg] of [
        ["branches", "branches-ignore"],
        ["tags", "tags-ignore"],
        ["paths", "paths-ignore"],
      ]) {
        if (keys.has(pos) && keys.has(neg)) {
          const loc = nodeLocation(lineCounter, ev.key);
          extraDiagnostics.push({
            file,
            line: loc.line,
            column: loc.column,
            path: `on.${evName}`,
            key: neg,
            kind: "invalid",
            code: "conflicting_filter",
            reason: `on.${evName} cannot combine ${pos} and ${neg}`,
            capability: `event.${evName}.${neg}`,
          });
        }
      }
    }
    configs[evName] = parsed;
  }
  return configs;
}

const M4_SUPPORTED_SCOPES = new Set([
  "actions",
  "attestations",
  "checks",
  "contents",
  "deployments",
  "id-token",
  "issues",
  "models",
  "packages",
  "pages",
  "pull-requests",
  "repository-projects",
  "security-events",
  "statuses",
]);

function extractPermissions(doc, val, path, file, lineCounter, extraDiagnostics) {
  if (isScalar(val) && typeof val.value === "string") {
    if (val.value === "read-all" || val.value === "write-all") {
      return val.value;
    }
    const loc = nodeLocation(lineCounter, val);
    extraDiagnostics.push({
      file,
      line: loc.line,
      column: loc.column,
      path,
      key: "permissions",
      kind: "invalid",
      code: "invalid_permissions",
      reason: `unsupported permissions shorthand ${val.value}`,
      capability: "permissions",
    });
    return null;
  }
  if (!isMap(val)) {
    return null;
  }
  const out = {};
  for (const pair of val.items) {
    const scope = isScalar(pair.key) ? String(pair.key.value ?? "") : "";
    const levelNode = deref(doc, pair.value);
    const level = isScalar(levelNode) ? String(levelNode.value ?? "") : "";
    if (!M4_SUPPORTED_SCOPES.has(scope)) {
      const loc = nodeLocation(lineCounter, pair.key);
      extraDiagnostics.push({
        file,
        line: loc.line,
        column: loc.column,
        path: `${path}.${scope}`,
        key: scope,
        kind: "unsupported",
        code: "unsupported_permission_scope",
        reason: `unsupported permission scope ${scope}`,
        capability: `permissions.${scope}`,
      });
      continue;
    }
    if (!["none", "read", "write"].includes(level)) {
      const loc = nodeLocation(lineCounter, pair.value ?? pair.key);
      extraDiagnostics.push({
        file,
        line: loc.line,
        column: loc.column,
        path: `${path}.${scope}`,
        key: scope,
        kind: "invalid",
        code: "invalid_permission_level",
        reason: `invalid permission level ${level} for ${scope}`,
        capability: `permissions.${scope}`,
      });
      continue;
    }
    out[scope] = level;
  }
  return out;
}

const ENVIRONMENT_NAME = /^[A-Za-z0-9._-]{1,255}$/;

/**
 * A job's environment as `{name, url, deployment}`, or null. The name must be a literal. `url`
 * is a string, literal or expression, that the supervisor evaluates after the steps; `deployment`
 * is a literal boolean. A reusable workflow call cannot name an environment.
 */
function extractEnvironment(doc, field, path, isCall, file, lineCounter, diagnostics) {
  const report = (node, at, kind, code, reason, capability) =>
    diagnostics.push({ file, ...nodeLocation(lineCounter, node), path: at, key: at.split(".").pop(), kind, code, reason, capability });
  if (isCall) {
    report(field.key, path, "unsupported", "environment-call", "a reusable workflow call cannot name an environment", "job.environment");
    return null;
  }
  let value = deref(doc, field.value);
  let valueNode = field.value;
  let url = null;
  let deployment = true;
  if (isMap(value)) {
    let name = null;
    for (const item of value.items) {
      const key = isScalar(item.key) ? String(item.key.value ?? "") : "";
      if (key === "name") {
        name = item;
      } else if (key === "url") {
        const urlValue = deref(doc, item.value);
        if (!isScalar(urlValue) || typeof urlValue.value !== "string") {
          report(item.value ?? item.key, `${path}.url`, "invalid", "environment-url", "environment url must be a string", "job.environment");
          return null;
        }
        url = urlValue.value;
      } else if (key === "deployment") {
        const flag = deref(doc, item.value);
        if (isScalar(flag) && typeof flag.value === "string" && flag.value.includes("${{")) {
          report(item.value, `${path}.deployment`, "unsupported", "environment-option", "environment deployment must be a literal true or false", "environment.deployment");
          return null;
        }
        if (!isScalar(flag) || typeof flag.value !== "boolean") {
          report(item.value ?? item.key, `${path}.deployment`, "invalid", "environment-deployment", "environment deployment must be true or false", "job.environment");
          return null;
        }
        deployment = flag.value;
      } else {
        report(item.key, `${path}.${key}`, "invalid", "environment-key", "environment takes only name, url and deployment", "job.environment");
        return null;
      }
    }
    if (name === null) {
      report(field.key, path, "invalid", "environment-name", "environment needs a name", "job.environment");
      return null;
    }
    value = deref(doc, name.value);
    valueNode = name.value;
  }
  if (!isScalar(value) || typeof value.value !== "string") {
    report(valueNode ?? field.key, path, "invalid", "environment-name", "environment name must be a string", "job.environment");
    return null;
  }
  if (value.value.includes("${{")) {
    report(valueNode, path, "unsupported", "environment-expression", "environment name must be a literal", "environment.expression");
    return null;
  }
  if (!ENVIRONMENT_NAME.test(value.value) || /^\.+$/.test(value.value)) {
    report(
      valueNode, path, "invalid", "environment-name",
      "environment names hold 1 to 255 letters, digits, '.', '_' or '-', and are not only dots", "job.environment",
    );
    return null;
  }
  return { name: value.value, url, deployment };
}

function isM3PromotedDiagnostic(diag) {
  if (!diag || diag.kind !== "unsupported") return false;
  const cap = String(diag.capability || "");
  // job.environment is checked again by buildPreview, which reports what stays unsupported.
  if (
    cap === "workflow.permissions" ||
    cap === "job.permissions" ||
    cap === "workflow.defaults" ||
    cap === "job.defaults" ||
    cap === "job.environment"
  ) {
    return true;
  }
  if (diag.code === "event" && cap.startsWith("event.")) {
    return M3_ENABLED_EVENTS.has(cap.slice("event.".length));
  }
  if (diag.code === "event-option" && cap.startsWith("event.")) {
    const rest = cap.slice("event.".length);
    const dot = rest.indexOf(".");
    if (dot > 0) {
      const ev = rest.slice(0, dot);
      const opt = rest.slice(dot + 1);
      return Boolean(M3_EVENT_OPTIONS[ev] && M3_EVENT_OPTIONS[ev].has(opt));
    }
  }
  return false;
}

function extractDispatchInputs(doc, onVal, eventName = "workflow_dispatch") {
  const inputs = {};
  if (!isMap(onVal)) return inputs;
  for (const ev of onVal.items) {
    const evName = isScalar(ev.key) ? String(ev.key.value ?? "") : "";
    if (evName !== eventName) continue;
    const evCfg = deref(doc, ev.value);
    if (!isMap(evCfg)) continue;
    for (const field of evCfg.items) {
      const fk = isScalar(field.key) ? String(field.key.value ?? "") : "";
      if (fk !== "inputs") continue;
      const inMap = deref(doc, field.value);
      if (!isMap(inMap)) continue;
      for (const inp of inMap.items) {
        const name = isScalar(inp.key) ? String(inp.key.value ?? "") : "";
        const spec = deref(doc, inp.value);
        if (!name) continue;
        const entry = { type: "string", required: false, default: null, options: [] };
        if (isMap(spec)) {
          for (const sf of spec.items) {
            const sk = isScalar(sf.key) ? String(sf.key.value ?? "") : "";
            const sv = deref(doc, sf.value);
            if (sk === "type" && isScalar(sv) && typeof sv.value === "string") {
              entry.type = sv.value;
            } else if (sk === "required" && isScalar(sv) && typeof sv.value === "boolean") {
              entry.required = sv.value;
            } else if (sk === "default" && isScalar(sv) && sv.value !== undefined) {
              entry.default = sv.value;
            } else if (sk === "options" && isSeq(sv)) {
              for (const opt of sv.items) {
                const ov = deref(doc, opt);
                if (isScalar(ov) && ov.value !== null && ov.value !== undefined) {
                  entry.options.push(String(ov.value));
                }
              }
            }
          }
        }
        inputs[name] = entry;
      }
    }
  }
  return inputs;
}

/**
 * `on.workflow_call` of a called workflow: typed inputs (as for dispatch) and output value
 * expressions, or null when the workflow cannot be called.
 */
function extractWorkflowCall(doc, onVal) {
  // `on: workflow_call` and `on: [workflow_call, …]` declare a call without inputs or outputs.
  if (isScalar(onVal)) return onVal.value === "workflow_call" ? { inputs: {}, outputs: {} } : null;
  if (isSeq(onVal)) {
    const named = onVal.items.some((item) => {
      const v = deref(doc, item);
      return isScalar(v) && v.value === "workflow_call";
    });
    return named ? { inputs: {}, outputs: {} } : null;
  }
  if (!isMap(onVal)) return null;
  const pair = onVal.items.find((ev) => isScalar(ev.key) && ev.key.value === "workflow_call");
  if (!pair) return null;
  const outputs = {};
  const cfg = deref(doc, pair.value);
  if (isMap(cfg)) {
    for (const field of cfg.items) {
      if (!isScalar(field.key) || field.key.value !== "outputs") continue;
      const outMap = deref(doc, field.value);
      if (!isMap(outMap)) continue;
      for (const out of outMap.items) {
        const name = isScalar(out.key) ? String(out.key.value ?? "") : "";
        const spec = deref(doc, out.value);
        if (!name || !isMap(spec)) continue;
        for (const sf of spec.items) {
          const sv = deref(doc, sf.value);
          if (isScalar(sf.key) && sf.key.value === "value" && isScalar(sv) && sv.value !== null) {
            outputs[name] = String(sv.value);
          }
        }
      }
    }
  }
  return { inputs: extractDispatchInputs(doc, onVal, "workflow_call"), outputs };
}

const PASSED_SECRET = /^\$\{\{\s*secrets\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}$/;

/**
 * A call job's `secrets`: "inherit", or upper-cased callee names mapped to the caller secret
 * each names. The profile refuses any other value, so entries it would refuse are left out.
 */
function extractCallSecrets(doc, val) {
  if (isScalar(val) && val.value === "inherit") return "inherit";
  const passed = {};
  if (!isMap(val)) return passed;
  for (const pair of val.items) {
    const name = isScalar(pair.key) && typeof pair.key.value === "string" ? pair.key.value : "";
    const v = deref(doc, pair.value);
    const match = isScalar(v) && typeof v.value === "string" ? PASSED_SECRET.exec(v.value) : null;
    if (name && match) passed[name.toUpperCase()] = match[1].toUpperCase();
  }
  return passed;
}

function extractEnvMap(doc, val) {
  const env = {};
  if (!isMap(val)) return env;
  for (const pair of val.items) {
    const k = isScalar(pair.key) ? String(pair.key.value ?? "") : "";
    const v = deref(doc, pair.value);
    if (k && isScalar(v) && v.value !== null && v.value !== undefined) {
      env[k] = String(v.value);
    }
  }
  return env;
}

const STRATEGY_MAX_DEPTH = 16;
const STRATEGY_MAX_NODES = 20000;

/**
 * Convert a guarded YAML node to plain JSON for the job graph: scalars keep their YAML type and
 * expression strings stay unevaluated. Throws when the value exceeds the depth or node bounds.
 */
function nodeToJson(doc, node, budget = { nodes: STRATEGY_MAX_NODES }, depth = 0) {
  const v = deref(doc, node);
  if (depth > STRATEGY_MAX_DEPTH || --budget.nodes < 0) throw new Error("strategy value exceeds the local bounds");
  if (isMap(v)) {
    const out = {};
    for (const pair of v.items) {
      const k = isScalar(pair.key) ? String(pair.key.value ?? "") : "";
      if (k) out[k] = nodeToJson(doc, pair.value, budget, depth + 1);
    }
    return out;
  }
  if (isSeq(v)) return v.items.map((item) => nodeToJson(doc, item, budget, depth + 1));
  if (isScalar(v)) {
    const x = v.value;
    if (x === null || x === undefined) return null;
    if (typeof x === "number") return Number.isFinite(x) ? x : String(x);
    if (typeof x === "boolean" || typeof x === "string") return x;
    return String(x);
  }
  return null;
}

/**
 * `concurrency` as `{ group, cancel_in_progress, queue }` with expressions unevaluated, or null
 * when absent or malformed (the GitHub parser reports malformed values). `cancel-in-progress: true`
 * with `queue: max` is refused here because the two modes contradict each other.
 */
function scalarGroup(value) {
  // YAML may type a group as a number or boolean; upstream still uses it as a string.
  if (typeof value === "string") return value || null;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  return null;
}

function extractConcurrency(doc, val, path, file, lineCounter, diagnostics) {
  if (isScalar(val)) {
    const group = scalarGroup(val.value);
    return group === null ? null : { group, cancel_in_progress: false, queue: "single" };
  }
  if (!isMap(val)) return null;
  const out = { group: null, cancel_in_progress: false, queue: "single" };
  for (const pair of val.items) {
    const k = isScalar(pair.key) ? String(pair.key.value ?? "") : "";
    const v = deref(doc, pair.value);
    if (!isScalar(v)) continue;
    if (k === "group" && scalarGroup(v.value) !== null) out.group = scalarGroup(v.value);
    else if (k === "cancel-in-progress" && (typeof v.value === "boolean" || typeof v.value === "string")) {
      out.cancel_in_progress = v.value;
    } else if (k === "queue" && (v.value === "single" || v.value === "max")) out.queue = v.value;
  }
  if (out.group === null) return null;
  if (out.cancel_in_progress === true && out.queue === "max") {
    diagnostics.push({
      file,
      ...nodeLocation(lineCounter, val),
      path,
      key: "queue",
      kind: "invalid",
      code: "concurrency-incompatible",
      reason: "cancel-in-progress: true cannot be combined with queue: max",
      capability: "graph.concurrency",
    });
  }
  return out;
}

/** Job `needs` as a list of job ids. */
function extractNeeds(doc, val) {
  if (isScalar(val) && typeof val.value === "string" && val.value) return [val.value];
  return extractStringList(doc, val);
}

function extractDefaults(doc, val) {
  const out = { shell: null, working_directory: null };
  if (!isMap(val)) return out;
  for (const pair of val.items) {
    const k = isScalar(pair.key) ? String(pair.key.value ?? "") : "";
    if (k !== "run") continue;
    const runMap = deref(doc, pair.value);
    if (!isMap(runMap)) continue;
    for (const rf of runMap.items) {
      const rk = isScalar(rf.key) ? String(rf.key.value ?? "") : "";
      const rv = deref(doc, rf.value);
      if (rk === "shell" && isScalar(rv) && typeof rv.value === "string") out.shell = rv.value;
      if (rk === "working-directory" && isScalar(rv) && typeof rv.value === "string") out.working_directory = rv.value;
    }
  }
  return out;
}

function parseWorkflowPreview(file, bytes, isRoot, triggers, runnerPools, jobs, rootMeta, extraDiagnostics) {
  const guard = guardDocument(bytes, file);
  if (!guard.doc || !isMap(deref(guard.doc, guard.doc.contents))) return;
  const doc = guard.doc;
  const root = deref(doc, doc.contents);
  let workflowEnv = {};
  let workflowDefaults = { shell: null, working_directory: null };
  let workflowPermissions = null;
  // Called workflows get the same file-level plan as the root so dispatch can flatten calls.
  const meta = { name: "", permissions: null, concurrency: null, call: null, jobPlans: [] };
  for (const pair of root.items) {
    const key = isScalar(pair.key) ? String(pair.key.value ?? "") : "";
    const val = deref(doc, pair.value);
    if (key === "name" && isScalar(val) && typeof val.value === "string") {
      meta.name = val.value;
    } else if (key === "env") workflowEnv = extractEnvMap(doc, val);
    else if (key === "defaults") workflowDefaults = extractDefaults(doc, val);
    else if (key === "concurrency") {
      meta.concurrency = extractConcurrency(doc, val, "concurrency", file, guard.lineCounter, extraDiagnostics);
      if (!isRoot && meta.concurrency) {
        // Called jobs run inside the caller's attempt, which has no slot for a second
        // workflow-level group; refuse instead of silently running without it.
        extraDiagnostics.push({
          file,
          ...nodeLocation(guard.lineCounter, pair.value),
          path: "concurrency",
          key: "concurrency",
          kind: "unsupported",
          code: "called-workflow-concurrency",
          reason: "workflow-level concurrency in a called workflow is not supported yet",
          capability: "graph.reusable_workflows",
        });
      }
    } else if (key === "permissions") {
      workflowPermissions = extractPermissions(doc, val, "permissions", file, guard.lineCounter, extraDiagnostics);
      meta.permissions = workflowPermissions;
    } else if (key === "on") {
      if (isRoot) {
        rootMeta.dispatchInputs = extractDispatchInputs(doc, val);
        rootMeta.triggerConfigs = extractTriggerConfigs(doc, val, file, guard.lineCounter, extraDiagnostics);
      } else {
        meta.call = extractWorkflowCall(doc, val);
      }
    }
  }
  if (isRoot) {
    rootMeta.workflowName = meta.name;
    rootMeta.workflowConcurrency = meta.concurrency;
    rootMeta.workflowPermissions = meta.permissions;
  }
  for (const pair of root.items) {
    const key = isScalar(pair.key) ? String(pair.key.value ?? "") : "";
    const val = deref(doc, pair.value);
    if (isRoot && key === "on") {
      if (isScalar(val) && typeof val.value === "string" && val.value) {
        triggers.add(val.value);
      } else if (isSeq(val)) {
        for (const item of val.items) {
          const v = deref(doc, item);
          if (isScalar(v) && typeof v.value === "string" && v.value) triggers.add(v.value);
        }
      } else if (isMap(val)) {
        for (const ev of val.items) {
          if (isScalar(ev.key) && typeof ev.key.value === "string" && ev.key.value) {
            triggers.add(ev.key.value);
          }
        }
      }
    } else if (key === "jobs" && isMap(val)) {
      for (const jobPair of val.items) {
        const jobId = isScalar(jobPair.key) ? String(jobPair.key.value ?? "") : "";
        const jobMap = deref(doc, jobPair.value);
        if (!jobId || !isMap(jobMap)) continue;
        let runsOn = null;
        let uses = null;
        let jobName = jobId;
        let jobIf = null;
        let jobTimeout = null;
        let jobPermissions = null;
        let hasStrategy = false;
        let jobStrategy = null;
        let jobNeeds = [];
        let jobOutputs = {};
        let jobContinueOnError = null;
        let jobConcurrency = null;
        let jobEnvironment = null;
        let environmentField = null;
        let callWith = {};
        let callSecrets = null;
        let jobEnv = { ...workflowEnv };
        let jobDefaults = { ...workflowDefaults };
        const steps = [];
        for (const field of jobMap.items) {
          const fk = isScalar(field.key) ? String(field.key.value ?? "") : "";
          const fv = deref(doc, field.value);
          if (fk === "runs-on") {
            if (isScalar(fv) && typeof fv.value === "string" && fv.value) {
              runsOn = fv.value;
              runnerPools.add(fv.value);
            } else if (isSeq(fv)) {
              const labels = [];
              for (const item of fv.items) {
                const lv = deref(doc, item);
                if (isScalar(lv) && typeof lv.value === "string" && lv.value) {
                  labels.push(lv.value);
                  runnerPools.add(lv.value);
                }
              }
              if (labels.length > 0) runsOn = labels;
            }
          } else if (fk === "uses" && isScalar(fv) && typeof fv.value === "string" && fv.value) {
            uses = fv.value;
          } else if (fk === "name" && isScalar(fv) && typeof fv.value === "string" && fv.value) {
            jobName = fv.value;
          } else if (fk === "if" && isScalar(fv) && fv.value !== null && fv.value !== undefined) {
            jobIf = String(fv.value);
          } else if (fk === "timeout-minutes" && isScalar(fv) && typeof fv.value === "number") {
            jobTimeout = fv.value;
          } else if (fk === "permissions") {
            jobPermissions = extractPermissions(
              doc,
              fv,
              `jobs.${jobId}.permissions`,
              file,
              guard.lineCounter,
              extraDiagnostics,
            );
          } else if (fk === "strategy") {
            hasStrategy = true;
            if (isMap(fv)) {
              try {
                const raw = nodeToJson(doc, fv);
                jobStrategy = {
                  matrix: raw.matrix ?? null,
                  fail_fast: raw["fail-fast"] ?? null,
                  max_parallel: raw["max-parallel"] ?? null,
                };
              } catch (err) {
                extraDiagnostics.push({
                  file,
                  ...nodeLocation(guard.lineCounter, field.value),
                  path: `jobs.${jobId}.strategy`,
                  key: "strategy",
                  kind: "invalid",
                  code: "strategy-too-large",
                  reason: err.message,
                  capability: "validation.limits",
                });
              }
            }
          } else if (fk === "concurrency") {
            jobConcurrency = extractConcurrency(
              doc, fv, `jobs.${jobId}.concurrency`, file, guard.lineCounter, extraDiagnostics,
            );
          } else if (fk === "environment") {
            environmentField = field;
          } else if (fk === "needs") {
            jobNeeds = extractNeeds(doc, fv);
          } else if (fk === "with" && isMap(fv)) {
            // Typed: a literal `false` must reach the callee as a boolean, not the string "false".
            try {
              const raw = nodeToJson(doc, fv);
              if (raw && typeof raw === "object" && !Array.isArray(raw)) callWith = raw;
            } catch (err) {
              extraDiagnostics.push({
                file,
                ...nodeLocation(guard.lineCounter, field.value),
                path: `jobs.${jobId}.with`,
                key: "with",
                kind: "invalid",
                code: "with-too-large",
                reason: err.message,
                capability: "validation.limits",
              });
            }
          } else if (fk === "secrets") {
            callSecrets = extractCallSecrets(doc, fv);
          } else if (fk === "outputs") {
            jobOutputs = extractEnvMap(doc, fv);
          } else if (fk === "continue-on-error" && isScalar(fv)) {
            if (typeof fv.value === "boolean") jobContinueOnError = fv.value;
            else if (typeof fv.value === "string") jobContinueOnError = fv.value;
          } else if (fk === "env") {
            jobEnv = { ...jobEnv, ...extractEnvMap(doc, fv) };
          } else if (fk === "defaults") {
            const d = extractDefaults(doc, fv);
            jobDefaults = {
              shell: d.shell ?? jobDefaults.shell,
              working_directory: d.working_directory ?? jobDefaults.working_directory,
            };
          } else if (fk === "steps" && isSeq(fv)) {
            let ordinal = 0;
            for (const stepNode of fv.items) {
              const sm = deref(doc, stepNode);
              if (!isMap(sm)) continue;
              ordinal += 1;
              const s = {
                ordinal,
                id: "",
                name: "",
                run: null,
                uses: null,
                with_inputs: {},
                shell: jobDefaults.shell,
                working_directory: jobDefaults.working_directory,
                env: {},
                if_expr: null,
                continue_on_error: false,
                timeout_minutes: null,
              };
              for (const sf of sm.items) {
                const sk = isScalar(sf.key) ? String(sf.key.value ?? "") : "";
                const sv = deref(doc, sf.value);
                if (sk === "id" && isScalar(sv) && typeof sv.value === "string") s.id = sv.value;
                else if (sk === "name" && isScalar(sv) && typeof sv.value === "string") s.name = sv.value;
                else if (sk === "run" && isScalar(sv) && typeof sv.value === "string") s.run = sv.value;
                else if (sk === "uses" && isScalar(sv) && typeof sv.value === "string") s.uses = sv.value;
                else if (sk === "with") s.with_inputs = extractEnvMap(doc, sv);
                else if (sk === "shell" && isScalar(sv) && typeof sv.value === "string") s.shell = sv.value;
                else if (sk === "working-directory" && isScalar(sv) && typeof sv.value === "string") s.working_directory = sv.value;
                else if (sk === "env") s.env = extractEnvMap(doc, sv);
                else if (sk === "if" && isScalar(sv) && sv.value !== null && sv.value !== undefined) s.if_expr = String(sv.value);
                else if (sk === "continue-on-error" && isScalar(sv) && (typeof sv.value === "boolean" || typeof sv.value === "string"))
                  s.continue_on_error = sv.value;
                else if (sk === "timeout-minutes" && isScalar(sv) && typeof sv.value === "number") s.timeout_minutes = sv.value;
              }
              if (!s.name) s.name = s.id || (s.uses ? `Run ${s.uses}` : `Step ${ordinal}`);
              steps.push(s);
            }
          }
        }
        if (environmentField) {
          jobEnvironment = extractEnvironment(
            doc, environmentField, `jobs.${jobId}.environment`, Boolean(uses), file, guard.lineCounter, extraDiagnostics,
          );
        }
        jobs.push({ file, id: jobId, runs_on: runsOn, uses });
        {
          meta.jobPlans.push({
            id: jobId,
            name: jobName,
            runs_on: runsOn,
            uses,
            has_strategy: hasStrategy,
            strategy: jobStrategy,
            needs: jobNeeds,
            outputs: jobOutputs,
            continue_on_error: jobContinueOnError,
            concurrency: jobConcurrency,
            if_expr: jobIf,
            timeout_minutes: jobTimeout,
            permissions: jobPermissions,
            environment: jobEnvironment?.name ?? null,
            environment_url: jobEnvironment?.url ?? null,
            deployment: jobEnvironment?.deployment ?? true,
            with: callWith,
            secrets: callSecrets,
            env: jobEnv,
            steps,
          });
        }
      }
    }
  }
  meta.jobPlans.sort((a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
  if (isRoot) rootMeta.jobPlans = meta.jobPlans;
  else rootMeta.calledWorkflows[file] = meta;
}

function inspectLocalAction(file, bytes, extraDiagnostics) {
  const guard = guardDocument(bytes, file);
  let using = null;
  if (!guard.doc || !isMap(deref(guard.doc, guard.doc.contents))) {
    return { using };
  }
  const doc = guard.doc;
  const root = deref(doc, doc.contents);
  for (const pair of root.items) {
    const key = isScalar(pair.key) ? String(pair.key.value ?? "") : "";
    if (key !== "runs") continue;
    const runs = deref(doc, pair.value);
    if (!isMap(runs)) continue;
    for (const field of runs.items) {
      const fk = isScalar(field.key) ? String(field.key.value ?? "") : "";
      const fv = deref(doc, field.value);
      if (fk === "using" && isScalar(fv) && typeof fv.value === "string") {
        using = fv.value;
      } else if ((fk === "main" || fk === "pre" || fk === "post") && isScalar(fv) && typeof fv.value === "string") {
        if (isEscapingEntry(fv.value)) {
          const loc = nodeLocation(guard.lineCounter, field.value ?? field.key);
          extraDiagnostics.push({
            file,
            line: loc.line,
            column: loc.column,
            path: `runs.${fk}`,
            key: fk,
            kind: "invalid",
            code: "action_entry_escape",
            reason: `runs.${fk} must stay inside the local action directory`,
            capability: "actions.local-reference",
          });
        }
      }
    }
  }
  return { using };
}

async function buildPreview(repoDir, rootPath, report, checkedWorkflows, checkedActions, localRefMap) {
  const triggers = new Set();
  const runnerPools = new Set();
  const jobs = [];
  const localDeps = [];
  const extraDiagnostics = [];
  const rootMeta = {
    workflowName: "",
    workflowPermissions: null,
    workflowConcurrency: null,
    dispatchInputs: {},
    triggerConfigs: {},
    jobPlans: [],
    calledWorkflows: {},
  };

  for (const entry of report.files) {
    const isWorkflow = checkedWorkflows.has(entry.file);
    const isAction = checkedActions.has(entry.file);
    const bytes = await readFile(join(repoDir, ...entry.file.split("/")));

    if (isWorkflow) {
      parseWorkflowPreview(entry.file, bytes, entry.file === rootPath, triggers, runnerPools, jobs, rootMeta, extraDiagnostics);
      if (entry.file !== rootPath) {
        localDeps.push({
          file: entry.file,
          sha256: entry.sha256,
          bytes: entry.bytes,
          kind: "local_workflow",
        });
      }
    }
    if (isAction) {
      const meta = inspectLocalAction(entry.file, bytes, extraDiagnostics);
      localDeps.push({
        file: entry.file,
        sha256: entry.sha256,
        bytes: entry.bytes,
        kind: "local_action",
        using: meta.using,
      });
    }
  }

  jobs.sort((a, b) => (a.file < b.file ? -1 : a.file > b.file ? 1 : a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
  const localReferences = [...localRefMap.values()].sort((a, b) =>
    a.kind < b.kind ? -1 : a.kind > b.kind ? 1 : a.ref < b.ref ? -1 : a.ref > b.ref ? 1 : 0,
  );

  return {
    extraDiagnostics,
    preview: {
      triggers: [...triggers].sort(),
      runner_pools: [...runnerPools].sort(),
      max_permissions: { contents: "read" },
      workflow_name: rootMeta.workflowName,
      workflow_permissions: rootMeta.workflowPermissions,
      workflow_concurrency: rootMeta.workflowConcurrency,
      jobs,
      dispatch_inputs: rootMeta.dispatchInputs,
      trigger_configs: rootMeta.triggerConfigs,
      job_plans: rootMeta.jobPlans,
      called_workflows: Object.fromEntries(
        Object.keys(rootMeta.calledWorkflows).sort().map((f) => [f, rootMeta.calledWorkflows[f]]),
      ),
      local_dependencies: localDeps,
      action_references: Object.fromEntries(checkedActions),
      local_references: localReferences,
      limits: {
        depth: LIMITS.depth,
        references: LIMITS.references,
        files: LIMITS.files,
        file_bytes: LIMITS.fileBytes,
        total_bytes: LIMITS.totalBytes,
        diagnostics: LIMITS.diagnostics,
        yaml_nesting: YAML_LIMITS.depth,
        yaml_source_nodes: YAML_LIMITS.nodes,
        yaml_aliases: YAML_LIMITS.aliases,
        yaml_expanded_nodes: YAML_LIMITS.expandedNodes,
        yaml_expanded_bytes: YAML_LIMITS.expandedBytes,
      },
    },
  };
}

async function run(argv) {
  try {
    if (argv.length !== 2) {
      throw new ValidationSetupError("usage", "usage: node preview.mjs REPOSITORY .github/workflows/NAME.yml");
    }
    const [repository, root] = argv;
    checkRootSpelling(root);
    const repoDir = await resolveRepository(repository);
    const baseChecker = await loadChecker();
    const checkedWorkflows = new Set();
    const checkedActions = new Map();
    const localRefMap = new Map();

    const recordingChecker = async (file, bytes, kind) => {
      if (kind === "workflow") checkedWorkflows.add(file);
      const checked = await baseChecker(file, bytes, kind);
      if (kind === "action") {
        const uses = (checked.references || []).filter((ref) => ref.kind === "action").map((ref) => ref.ref);
        checkedActions.set(file, [...new Set(uses)]);
      }
      for (const ref of checked?.references || []) {
        if (typeof ref.ref === "string" && ref.ref.startsWith("./")) {
          const dedupeKey = `${ref.kind}\0${ref.ref}`;
          if (!localRefMap.has(dedupeKey)) {
            localRefMap.set(dedupeKey, { kind: ref.kind, ref: ref.ref });
          }
        }
      }
      return checked;
    };

    const report = await validateRepository({ repository: repoDir, root, checkDocument: recordingChecker });
    const isMissingRoot =
      report.files.length === 0 &&
      report.diagnostics.length === 1 &&
      report.diagnostics[0].file === root &&
      report.diagnostics[0].path === "$" &&
      report.diagnostics[0].code === "file_not_found";
    if (isMissingRoot) {
      throw new ValidationSetupError("root_not_found", `${root} does not exist in the repository`);
    }
    const { preview, extraDiagnostics } = await buildPreview(
      repoDir,
      root,
      report,
      checkedWorkflows,
      checkedActions,
      localRefMap,
    );
    const baseDiagnostics = (report.diagnostics || []).filter((d) => !isM3PromotedDiagnostic(d));
    const diagnostics = extraDiagnostics.length > 0 ? [...baseDiagnostics, ...extraDiagnostics] : baseDiagnostics;
    let status = "valid";
    if (diagnostics.some((d) => d.kind === "invalid")) status = "invalid";
    else if (diagnostics.some((d) => d.kind === "unsupported")) status = "unsupported";
    return {
      code: status === "valid" ? 0 : 1,
      report: { ...report, status, diagnostics, preview },
    };
  } catch (e) {
    const known = e instanceof ValidationSetupError;
    const error = known
      ? { code: e.code, reason: e.message }
      : { code: "internal_error", reason: "validation stopped on an unexpected error" };
    return { code: 2, report: { version: 1, executable: false, error } };
  }
}

if (import.meta.main) {
  const { code, report } = await run(process.argv.slice(2));
  process.stdout.write(`${JSON.stringify(report)}\n`);
  process.exitCode = code;
}
