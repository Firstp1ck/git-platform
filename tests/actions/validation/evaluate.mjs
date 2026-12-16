// Control-plane expression evaluation for the job graph.
//
//   node tests/actions/validation/evaluate.mjs < request.json
//
// Reads one JSON request on stdin and prints one JSON object on stdout. Nothing is executed
// or fetched. Two modes:
//
//   { "mode": "gate", "jobs": [...], "contexts": {...}, "needs_map": {...}, "results": {...},
//     "cancelled": bool, "limits": {...} }
//     Evaluates each ready job's `if:` (with job-level status functions derived from its
//     `needs` results and its ancestors' results), then its strategy: matrix expansion,
//     fail-fast, max-parallel and the per-cell `continue-on-error` and `concurrency`. An optional
//     `workflow_concurrency` spec is evaluated with the github, inputs and vars contexts.
//     A job with `kind: "call"` is a reusable workflow call: its `if:` and typed `with:` inputs
//     are evaluated instead of a strategy. Jobs inside a call carry `local_needs` (their
//     `needs.<id>` names mapped to graph keys) and the call's `inputs`. `call_outputs` lists
//     finished calls, nested calls first, whose `workflow_call` outputs are evaluated from their
//     member jobs before any job; the report returns those marked `report` so the caller can
//     plan with them. A call whose outputs exceed MAX_CALL_OUTPUT_BYTES, or would take the
//     reported outputs past MAX_REPORTED_CALL_OUTPUT_BYTES, is listed in
//     `call_outputs_too_large` instead, and every job that needs it fails with
//     `needs_outputs_too_large`. A job whose own result encodes past MAX_JOB_REPORT_BYTES fails
//     with `graph_too_large`; one that fits but would take the reported jobs past
//     MAX_REPORTED_JOB_BYTES is listed in `deferred` for the caller to evaluate in a later round.
//   { "mode": "expr", "cases": [{ "expr", "contexts", "status" }] }
//     Evaluates single expressions; used to hold the supervisor's Python port to upstream.
//
// Exit 0 with a result, 2 for malformed requests ({ "error": { "code", "reason" } }).
import { Evaluator, Lexer, Parser, data } from "@actions/expressions";
import { equals, truthy } from "@actions/expressions/result";

export const MAX_MATRIX_CELLS = 256;
const MAX_INPUT_BYTES = 4 * 1024 * 1024;
// Output expressions can repeat their inputs (`format('{0}{0}', …)`), so evaluated call outputs
// are bounded here: per call like one `needs` context, and in total well under the caller's
// 8 MiB output limit. A nested call over the bound makes every call that reads it too large.
export const MAX_CALL_OUTPUT_BYTES = 1024 * 1024;
export const MAX_REPORTED_CALL_OUTPUT_BYTES = 4 * 1024 * 1024;
// Matrix cells can repeat large needs values, so job results are bounded too: one job at most
// 3 MiB, and the jobs of one report together at most 3 MiB, which with the call outputs keeps the
// report under the caller's 8 MiB output limit. The first job always fits, so each round decides
// at least one.
export const MAX_JOB_REPORT_BYTES = 3 * 1024 * 1024;
export const MAX_REPORTED_JOB_BYTES = 3 * 1024 * 1024;
const STATUS = ["success", "failure", "cancelled", "always"];
const JOB_IF_CONTEXTS = ["github", "needs", "vars", "inputs"];
const STRATEGY_CONTEXTS = ["github", "needs", "vars", "inputs"];
const CELL_CONTEXTS = ["github", "needs", "strategy", "vars", "matrix", "inputs"];
const CALL_WITH_CONTEXTS = ["github", "needs", "strategy", "matrix", "inputs", "vars"];
const CALL_DEFAULT_CONTEXTS = ["github", "vars"];
const CALL_OUTPUT_CONTEXTS = ["github", "jobs", "inputs", "vars"];

export class GateError extends Error {
  constructor(code, reason) {
    super(reason);
    this.code = code;
  }
}

function toData(value) {
  return JSON.parse(JSON.stringify(value ?? null), data.reviver);
}

function fromData(value) {
  return JSON.parse(JSON.stringify(value, data.replacer) ?? "null");
}

function statusFunctions(status) {
  const map = new Map();
  for (const name of STATUS) {
    const result = Boolean(status?.[name]);
    map.set(name, { name, description: "", minArgs: 0, maxArgs: 0, call: () => new data.BooleanData(result) });
  }
  return map;
}

function parse(body, contextNames, functions) {
  const { tokens } = new Lexer(body).lex();
  const tree = new Parser(tokens, contextNames, [...functions.values()]).parse();
  if (!tree) throw new GateError("expression_error", "empty expression");
  return tree;
}

/** Evaluate one expression body and return plain JSON. */
export function evaluateExpression(body, contexts, status) {
  const functions = statusFunctions(status);
  const tree = parse(body, Object.keys(contexts), functions);
  const dict = toData(contexts);
  return fromData(new Evaluator(tree, dict, functions).evaluate());
}

function* templateSpans(text) {
  let i = 0;
  for (;;) {
    const start = text.indexOf("${{", i);
    if (start < 0) return;
    let j = start + 3;
    let inStr = false;
    for (; j < text.length; j++) {
      const c = text[j];
      if (inStr) {
        if (c === "'") {
          if (text[j + 1] === "'") {
            j++;
            continue;
          }
          inStr = false;
        }
      } else if (c === "'") inStr = true;
      else if (text.startsWith("}}", j)) break;
    }
    if (j >= text.length) throw new GateError("expression_error", "unterminated ${{ expression");
    yield [start, j + 2, text.slice(start + 3, j)];
    i = j + 2;
  }
}

function coerceString(value) {
  return toData(value).coerceString();
}

/** Interpolate a template; a string that is exactly one span keeps the value's type. */
export function evaluateTemplate(text, contexts, status) {
  if (typeof text !== "string" || !text.includes("${{")) return text;
  const spans = [...templateSpans(text)];
  if (spans.length === 1 && spans[0][0] === 0 && spans[0][1] === text.length) {
    return evaluateExpression(spans[0][2], contexts, status);
  }
  let out = "";
  let pos = 0;
  for (const [start, end, body] of spans) {
    out += text.slice(pos, start) + coerceString(evaluateExpression(body, contexts, status));
    pos = end;
  }
  return out + text.slice(pos);
}

function evaluateDeep(value, contexts, status, depth = 0) {
  if (depth > 16) throw new GateError("matrix_invalid", "matrix nesting exceeds 16 levels");
  if (typeof value === "string") return evaluateTemplate(value, contexts, status);
  if (Array.isArray(value)) return value.map((v) => evaluateDeep(v, contexts, status, depth + 1));
  if (value && typeof value === "object") {
    const out = {};
    for (const [k, v] of Object.entries(value)) out[k] = evaluateDeep(v, contexts, status, depth + 1);
    return out;
  }
  return value;
}

function conditionBody(ifExpr) {
  if (ifExpr === null || ifExpr === undefined || (typeof ifExpr === "string" && !ifExpr.trim())) return "success()";
  if (typeof ifExpr === "boolean") return ifExpr ? "true" : "false";
  let raw = String(ifExpr).trim();
  if (raw.includes("${{")) {
    const spans = [...templateSpans(raw)];
    if (spans.length === 1 && spans[0][0] === 0 && spans[0][1] === raw.length) raw = spans[0][2].trim();
  }
  return raw;
}

function callsStatus(node) {
  if (!node || typeof node !== "object") return false;
  if (node.functionName && STATUS.includes(node.functionName.lexeme.toLowerCase())) return true;
  for (const key of ["expr", "left", "right", "group", "index"]) if (callsStatus(node[key])) return true;
  if (Array.isArray(node.args) && node.args.some(callsStatus)) return true;
  return false;
}

/** Evaluate a job `if:` with GitHub's implicit `success() &&` rule. */
export function evaluateCondition(ifExpr, contexts, status) {
  const functions = statusFunctions(status);
  const tree = parse(conditionBody(ifExpr), Object.keys(contexts), functions);
  if (!callsStatus(tree) && !status.success) return false;
  return truthy(new Evaluator(tree, toData(contexts), functions).evaluate());
}

function isTrue(value) {
  return truthy(toData(value));
}

export const MAX_CONCURRENCY_GROUP = 400;
const WORKFLOW_CONCURRENCY_CONTEXTS = ["github", "inputs", "vars"];

/**
 * Evaluate a `concurrency` spec ({ group, cancel_in_progress, queue }) to concrete values.
 * Throws GateError("concurrency_invalid") for an empty or oversized group, an unknown queue
 * mode, or cancel-in-progress combined with queue: max.
 */
export function evaluateConcurrency(spec, contexts, status) {
  if (!spec || typeof spec !== "object") return null;
  const group = coerceString(evaluateTemplate(spec.group, contexts, status));
  if (!group) throw new GateError("concurrency_invalid", "concurrency group evaluated to an empty string");
  if (group.length > MAX_CONCURRENCY_GROUP) {
    throw new GateError("concurrency_invalid", `concurrency group exceeds ${MAX_CONCURRENCY_GROUP} characters`);
  }
  const raw = spec.cancel_in_progress;
  const cancelInProgress = raw === undefined || raw === null ? false : isTrue(evaluateTemplate(raw, contexts, status));
  const queue = spec.queue ?? "single";
  if (queue !== "single" && queue !== "max") throw new GateError("concurrency_invalid", "queue must be single or max");
  if (cancelInProgress && queue === "max") {
    throw new GateError("concurrency_invalid", "cancel-in-progress cannot be combined with queue: max");
  }
  return { group, cancel_in_progress: cancelInProgress, queue };
}

function coerceInput(name, spec, value) {
  const type = spec?.type ?? "string";
  if (type === "boolean") {
    if (typeof value !== "boolean") throw new GateError("call_input_type", `input ${name} must be a boolean`);
    return value;
  }
  if (type === "number") {
    if (typeof value !== "number" || !Number.isFinite(value)) {
      throw new GateError("call_input_type", `input ${name} must be a number`);
    }
    return value;
  }
  if (value !== null && typeof value === "object") {
    throw new GateError("call_input_type", `input ${name} must be a string`);
  }
  return coerceString(value);
}

/**
 * The `inputs` a reusable workflow call passes to its callee: each declared input from `with:`
 * (evaluated, keeping its type), else its default, else the upstream empty value for its type.
 */
export function evaluateCallInputs(call, contexts, status) {
  const specs = call.input_specs && typeof call.input_specs === "object" ? call.input_specs : {};
  const given = call.with && typeof call.with === "object" ? call.with : {};
  for (const name of Object.keys(given)) {
    if (!Object.hasOwn(specs, name)) throw new GateError("call_input_unknown", `input ${name} is not declared`);
  }
  const out = {};
  for (const [name, spec] of Object.entries(specs)) {
    if (Object.hasOwn(given, name)) {
      out[name] = coerceInput(name, spec, evaluateDeep(given[name], pick(contexts, CALL_WITH_CONTEXTS), status));
    } else if (spec?.default !== null && spec?.default !== undefined) {
      out[name] = coerceInput(name, spec, evaluateTemplate(spec.default, pick(contexts, CALL_DEFAULT_CONTEXTS), status));
    } else if (spec?.required) {
      throw new GateError("call_input_missing", `required input ${name} is not provided`);
    } else {
      out[name] = spec?.type === "boolean" ? false : spec?.type === "number" ? 0 : "";
    }
  }
  return out;
}

/** A finished call's `workflow_call` outputs, evaluated from its member jobs; always strings. */
export function evaluateCallOutputs(entry, contexts) {
  const status = { success: true, failure: false, cancelled: false, always: true };
  const ctx = pick({ ...contexts, jobs: entry.jobs ?? {}, inputs: entry.inputs ?? {} }, CALL_OUTPUT_CONTEXTS);
  const outputs = {};
  for (const [name, value] of Object.entries(entry.exprs ?? {})) {
    try {
      outputs[name] = coerceString(evaluateTemplate(value, ctx, status));
    } catch {
      // An output that cannot be evaluated is empty, as an unset job output is upstream.
      outputs[name] = "";
    }
  }
  return outputs;
}

// Matrix include/exclude matching uses expression equality for scalars, so `1` matches `'1'`
// as it does upstream, and structural equality for mappings and lists.
function sameValue(a, b) {
  if ((a !== null && typeof a === "object") || (b !== null && typeof b === "object")) {
    return JSON.stringify(a) === JSON.stringify(b);
  }
  return equals(toData(a), toData(b));
}

/**
 * Expand an evaluated matrix object using GitHub's rules: cartesian product of the dimension
 * vectors in key order, then `exclude` (partial match), then `include` (merge into every original
 * combination it does not contradict, otherwise append it as a standalone combination).
 */
export function expandMatrix(matrix, limit = MAX_MATRIX_CELLS) {
  if (matrix === null || typeof matrix !== "object" || Array.isArray(matrix)) {
    throw new GateError("matrix_invalid", "strategy.matrix must evaluate to a mapping");
  }
  const dims = [];
  let include = [];
  let exclude = [];
  for (const [key, value] of Object.entries(matrix)) {
    if (key === "include" || key === "exclude") {
      if (!Array.isArray(value) || value.some((v) => v === null || typeof v !== "object" || Array.isArray(v))) {
        throw new GateError("matrix_invalid", `matrix ${key} must be a list of mappings`);
      }
      if (key === "include") include = value;
      else exclude = value;
      continue;
    }
    if (!Array.isArray(value)) throw new GateError("matrix_invalid", `matrix vector '${key}' must be a list`);
    if (value.length === 0) throw new GateError("matrix_empty", `matrix vector '${key}' does not contain any values`);
    dims.push([key, value]);
  }
  let product = dims.length ? 1 : 0;
  for (const [, values] of dims) {
    product *= values.length;
    if (product > limit) throw new GateError("matrix_too_large", `matrix expands to more than ${limit} jobs`);
  }
  let combos = dims.length ? [{}] : [];
  for (const [key, values] of dims) {
    const next = [];
    for (const combo of combos) for (const v of values) next.push({ ...combo, [key]: v });
    combos = next;
  }
  combos = combos.filter((combo) => !exclude.some((ex) => Object.entries(ex).every(([k, v]) => k in combo && sameValue(combo[k], v))));
  const originalKeys = new Set(dims.map(([k]) => k));
  const cells = combos.map((c) => ({ ...c }));
  const standalone = [];
  for (const entry of include) {
    let matched = false;
    for (let i = 0; i < combos.length; i++) {
      const fits = Object.entries(entry).every(([k, v]) => !originalKeys.has(k) || sameValue(combos[i][k], v));
      if (!fits) continue;
      matched = true;
      for (const [k, v] of Object.entries(entry)) if (!originalKeys.has(k)) cells[i][k] = v;
    }
    if (!matched) standalone.push({ ...entry });
  }
  const all = cells.concat(standalone);
  if (all.length === 0) throw new GateError("matrix_empty", "matrix does not produce any jobs");
  if (all.length > limit) throw new GateError("matrix_too_large", `matrix expands to more than ${limit} jobs`);
  return all;
}

// Job-level status functions look at every ancestor, not only the direct needs: a failure or skip
// anywhere up the chain keeps success() false (so an implicit `if:` skips the job even after an
// intermediate always() job succeeded), and failure() stays true for a job whose need was skipped.
function ancestorResults(jobId, needsMap, results) {
  const seen = new Set();
  const stack = [...(needsMap[jobId] ?? [])];
  const out = [];
  while (stack.length) {
    const id = stack.pop();
    if (seen.has(id)) continue;
    seen.add(id);
    out.push(results[id]);
    stack.push(...(needsMap[id] ?? []));
  }
  return out;
}

function jobStatus(job, needsCtx, request, cancelled) {
  const needs = Array.isArray(job.needs) ? job.needs : [];
  const needsMap = request.needs_map ?? { [job.id]: needs };
  const results = { ...(request.results ?? {}) };
  for (const n of needs) results[n] ??= needsCtx[n]?.result;
  const ancestors = ancestorResults(job.id, { ...needsMap, [job.id]: needs }, results);
  const allSucceeded = ancestors.every((r) => r === "success");
  const failed = ancestors.some((r) => r === "failure");
  return { success: !cancelled && allSucceeded, failure: !cancelled && failed, cancelled, always: true };
}

function pick(contexts, names) {
  const out = {};
  for (const n of names) out[n] = contexts[n] ?? (n === "needs" ? {} : null);
  return out;
}

function gateJob(job, request, contexts, limits) {
  const needs = Array.isArray(job.needs) ? job.needs : [];
  const needsCtx = {};
  const named = job.local_needs && typeof job.local_needs === "object" ? Object.entries(job.local_needs) : needs.map((n) => [n, n]);
  for (const [name, key] of named) needsCtx[name] = contexts.needs?.[key] ?? { result: "skipped", outputs: {} };
  const ctx = { ...contexts, needs: needsCtx };
  if (Object.hasOwn(job, "inputs")) ctx.inputs = job.inputs ?? {};
  const graphNeeds = {};
  for (const [name, key] of named) graphNeeds[key] = needsCtx[name];
  const status = jobStatus(job, graphNeeds, request, Boolean(request.cancelled));
  const run = evaluateCondition(job.if_expr, pick(ctx, JOB_IF_CONTEXTS), status);
  if (!run) {
    // A skip is attributed to the needs when the (possibly implicit) success() gate is what failed.
    const tree = parse(conditionBody(job.if_expr), JOB_IF_CONTEXTS, statusFunctions(status));
    const gatedOnSuccess = conditionBody(job.if_expr) === "success()" || !callsStatus(tree);
    return { run: false, cells: [], skip_reason: gatedOnSuccess && !status.success ? "needs_not_successful" : "condition_false" };
  }

  if (job.kind === "call") {
    return { run: true, cells: [], inputs: evaluateCallInputs(job, ctx, status) };
  }

  const strategy = job.strategy && typeof job.strategy === "object" ? job.strategy : null;
  const sctx = pick(ctx, STRATEGY_CONTEXTS);
  let matrixCells = [null];
  let failFast = true;
  let maxParallel = null;
  if (strategy) {
    if (strategy.matrix !== undefined && strategy.matrix !== null) {
      const evaluated = evaluateDeep(strategy.matrix, sctx, status);
      matrixCells = expandMatrix(evaluated, Math.min(MAX_MATRIX_CELLS, limits.max_matrix ?? MAX_MATRIX_CELLS));
    }
    if (strategy.fail_fast !== undefined && strategy.fail_fast !== null) {
      const v = evaluateDeep(strategy.fail_fast, sctx, status);
      failFast = isTrue(v);
    }
    if (strategy.max_parallel !== undefined && strategy.max_parallel !== null) {
      const v = Number(evaluateDeep(strategy.max_parallel, sctx, status));
      if (!Number.isFinite(v) || v < 1) throw new GateError("strategy_invalid", "max-parallel must be a positive number");
      maxParallel = Math.floor(v);
    }
  }
  const total = matrixCells.length;
  const cells = matrixCells.map((matrix, index) => {
    const strategyCtx = { "fail-fast": failFast, "job-index": index, "job-total": total, "max-parallel": maxParallel ?? total };
    let coe = false;
    if (job.continue_on_error !== undefined && job.continue_on_error !== null) {
      const cctx = pick({ ...ctx, matrix: matrix ?? {}, strategy: strategyCtx }, CELL_CONTEXTS);
      coe = isTrue(evaluateDeep(job.continue_on_error, cctx, status));
    }
    const cell = { matrix, continue_on_error: coe, strategy: strategyCtx };
    if (job.concurrency) {
      const cctx = pick({ ...ctx, matrix: matrix ?? {}, strategy: strategyCtx }, CELL_CONTEXTS);
      cell.concurrency = evaluateConcurrency(job.concurrency, cctx, status);
    }
    return cell;
  });
  return { run: true, cells, fail_fast: failFast, max_parallel: maxParallel };
}

/** Evaluate a gate request; each job reports either a result or its own error. */
export function gate(request) {
  const contexts = { ...(request.contexts && typeof request.contexts === "object" ? request.contexts : {}) };
  const callOutputs = {};
  const reportedOutputs = {};
  const tooLarge = new Set();
  if (Array.isArray(request.call_outputs)) {
    // Entries come nested calls first; a member that is itself a call names it by key.
    contexts.needs = { ...(contexts.needs ?? {}) };
    let reportedBytes = 0;
    for (const entry of request.call_outputs) {
      const jobs = {};
      let readsTooLarge = false;
      for (const [name, member] of Object.entries(entry.jobs ?? {})) {
        if (Object.hasOwn(member, "call")) {
          readsTooLarge ||= tooLarge.has(member.call);
          jobs[name] = { result: member.result ?? "skipped", outputs: callOutputs[member.call] ?? {} };
        } else {
          jobs[name] = member;
        }
      }
      const report = entry.report !== false;
      let outputs = readsTooLarge ? null : evaluateCallOutputs({ ...entry, jobs }, contexts);
      if (outputs !== null) {
        const size = Buffer.byteLength(JSON.stringify(outputs), "utf8");
        if (size > MAX_CALL_OUTPUT_BYTES || (report && reportedBytes + size > MAX_REPORTED_CALL_OUTPUT_BYTES)) {
          outputs = null;
        } else if (report) {
          reportedBytes += size;
        }
      }
      if (outputs === null) {
        tooLarge.add(entry.key);
        outputs = {};
      } else if (report) {
        reportedOutputs[entry.key] = outputs;
      }
      callOutputs[entry.key] = outputs;
      contexts.needs[entry.key] = { result: entry.result ?? "skipped", outputs };
    }
  }
  const limits = request.limits && typeof request.limits === "object" ? request.limits : {};
  const out = {};
  const deferred = [];
  let reportedJobBytes = 0;
  const admit = (id, result) => {
    let size = Buffer.byteLength(JSON.stringify(result), "utf8");
    if (size > MAX_JOB_REPORT_BYTES) {
      result = {
        run: false,
        cells: [],
        error: { code: "graph_too_large", reason: `the evaluated job exceeds ${MAX_JOB_REPORT_BYTES} bytes` },
      };
      size = Buffer.byteLength(JSON.stringify(result), "utf8");
    } else if (reportedJobBytes + size > MAX_REPORTED_JOB_BYTES) {
      deferred.push(id);
      return;
    }
    reportedJobBytes += size;
    out[id] = result;
  };
  for (const job of request.jobs ?? []) {
    const oversized = (job.needs ?? []).find((n) => tooLarge.has(n));
    if (oversized !== undefined) {
      admit(job.id, {
        run: false,
        cells: [],
        error: {
          code: "needs_outputs_too_large",
          reason: `the outputs of ${String(oversized).slice(0, 200)} exceed ${MAX_CALL_OUTPUT_BYTES} bytes`,
        },
      });
      continue;
    }
    let result;
    try {
      result = gateJob(job, request, contexts, limits);
    } catch (err) {
      const code = err instanceof GateError ? err.code : "expression_error";
      result = { run: false, cells: [], error: { code, reason: String(err.message).slice(0, 500) } };
    }
    admit(job.id, result);
  }
  const report = { jobs: out, call_outputs: reportedOutputs };
  if (deferred.length > 0) report.deferred = deferred;
  if (tooLarge.size > 0) report.call_outputs_too_large = [...tooLarge];
  if (request.workflow_concurrency) {
    try {
      const status = { success: true, failure: false, cancelled: false, always: true };
      report.workflow_concurrency = evaluateConcurrency(
        request.workflow_concurrency,
        pick(contexts, WORKFLOW_CONCURRENCY_CONTEXTS),
        status,
      );
    } catch (err) {
      const code = err instanceof GateError ? err.code : "concurrency_invalid";
      report.workflow_concurrency = { error: { code, reason: String(err.message).slice(0, 500) } };
    }
  }
  return report;
}

/**
 * Evaluate expression cases for differential testing. `string` is the upstream string coercion
 * of the result, which also pins NaN, Infinity and number formatting that JSON cannot carry.
 */
export function expr(request) {
  return {
    results: (request.cases ?? []).map((c) => {
      try {
        const functions = statusFunctions(c.status ?? {});
        const contexts = c.contexts ?? {};
        const tree = parse(c.expr, Object.keys(contexts), functions);
        const result = new Evaluator(tree, toData(contexts), functions).evaluate();
        return { ok: true, value: fromData(result), string: result.coerceString(), truthy: truthy(result) };
      } catch (err) {
        return { ok: false, error: String(err.message).slice(0, 200) };
      }
    }),
  };
}

async function readStdin() {
  const chunks = [];
  let size = 0;
  for await (const chunk of process.stdin) {
    size += chunk.length;
    if (size > MAX_INPUT_BYTES) throw new GateError("request_too_large", "request exceeds 4 MiB");
    chunks.push(chunk);
  }
  return Buffer.concat(chunks).toString("utf8");
}

async function main() {
  let request;
  try {
    request = JSON.parse(await readStdin());
  } catch (err) {
    process.stdout.write(JSON.stringify({ error: { code: err.code ?? "request_invalid", reason: "request is not valid JSON" } }));
    process.exitCode = 2;
    return;
  }
  if (request?.mode === "gate") process.stdout.write(JSON.stringify(gate(request)));
  else if (request?.mode === "expr") process.stdout.write(JSON.stringify(expr(request)));
  else {
    process.stdout.write(JSON.stringify({ error: { code: "request_invalid", reason: "mode must be gate or expr" } }));
    process.exitCode = 2;
  }
}

if (import.meta.url === `file://${process.argv[1]}`) await main();
