// Controller-side M0 parse and admission check.
//
// Usage: node parse.mjs <node_modules dir> <workflow.yml> [recorded-outputs.json]
//
// Parses one workflow with the pinned @actions/workflow-parser, converts it,
// applies the M0 capability gate and, when recorded outputs are given,
// evaluates each job's matrix expression with the pinned @actions/expressions
// evaluator. Prints one JSON document. It never executes workflow content.
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import { basename, join } from "node:path";
import { pathToFileURL } from "node:url";

const [modulesDir, workflowPath, outputsPath] = process.argv.slice(2);
if (!modulesDir || !workflowPath) {
  console.error("usage: node parse.mjs <node_modules> <workflow.yml> [recorded-outputs.json]");
  process.exit(2);
}
// The published package imports its JSON schema without an import attribute,
// which Node rejects. Supply the attribute for .json files only.
registerHooks({
  load(url, context, nextLoad) {
    if (url.endsWith(".json")) return nextLoad(url, { ...context, importAttributes: { type: "json" } });
    return nextLoad(url, context);
  },
});
const load = (p) => import(pathToFileURL(join(modulesDir, p)).href);
const wp = await load("@actions/workflow-parser/dist/index.js");
const ex = await load("@actions/expressions/dist/index.js");

// Keys the M0 experiment can enforce or observe. Anything else is refused by
// name before admission, even on a job whose condition is false.
const M0_KEYS = {
  root: new Set(["name", "on", "jobs"]),
  job: new Set(["runs-on", "needs", "outputs", "strategy", "steps", "if", "name"]),
  strategy: new Set(["matrix"]),
  step: new Set(["name", "id", "run", "uses", "with", "env", "if", "shell", "continue-on-error", "timeout-minutes"]),
};
const M0_LABELS = new Set(["ubuntu-latest"]);
const REVIEWED_ACTIONS = new Map([
  ["actions/upload-artifact@v4", "ea165f8d65b6e75b540449e92b4886f43607fa02"],
  ["actions/download-artifact@v5", "634f93cb2916e3fdff6788551b99b062d0335ce0"],
  ["actions/checkout@11d5960a326750d5838078e36cf38b85af677262", "11d5960a326750d5838078e36cf38b85af677262"],
  ["actions/cache@0057852bfaa89a56745cba8c7296529d2fc39830", "0057852bfaa89a56745cba8c7296529d2fc39830"],
]);

const content = readFileSync(workflowPath, "utf8");
const parsed = wp.parseWorkflow({ name: basename(workflowPath), content }, new wp.NoOperationTraceWriter());
const parseErrors = parsed.context.errors.getErrors().map((e) => e.message);
const refusals = [];

function keyName(k) {
  return k.toString();
}
function refuse(path, token, reason) {
  refusals.push({ path, line: token?.line ?? null, key: path.split(".").pop(), reason });
}
function gateMapping(token, allowed, path) {
  if (!token || !wp.isMapping(token)) return;
  for (let i = 0; i < token.count; i++) {
    const { key, value } = token.get(i);
    const name = keyName(key);
    if (!allowed.has(name)) refuse(path ? `${path}.${name}` : name, key, "unsupported capability in M0");
    else void value;
  }
}

const root = parsed.value;
gateMapping(root, M0_KEYS.root, "");
const jobsToken = root && wp.isMapping(root) ? root.find("jobs") : undefined;
if (jobsToken && wp.isMapping(jobsToken)) {
  for (let i = 0; i < jobsToken.count; i++) {
    const { key, value } = jobsToken.get(i);
    const jp = `jobs.${keyName(key)}`;
    gateMapping(value, M0_KEYS.job, jp);
    if (!wp.isMapping(value)) continue;
    gateMapping(value.find("strategy"), M0_KEYS.strategy, `${jp}.strategy`);
    const matrix = value.find("strategy") && wp.isMapping(value.find("strategy")) ? value.find("strategy").find("matrix") : undefined;
    if (matrix && wp.isMapping(matrix)) {
      for (let m = 0; m < matrix.count; m++) {
        const mk = keyName(matrix.get(m).key);
        if (mk === "include" || mk === "exclude" || matrix.count > 1)
          refuse(`${jp}.strategy.matrix.${mk}`, matrix.get(m).key, "only a single matrix dimension is supported in M0");
      }
    }
    const runsOn = value.find("runs-on");
    if (runsOn && wp.isString(runsOn) && !M0_LABELS.has(runsOn.value))
      refuse(`${jp}.runs-on`, runsOn, `label ${runsOn.value} has no mapped pool`);
    const steps = value.find("steps");
    if (steps && wp.isSequence(steps)) {
      for (let s = 0; s < steps.count; s++) {
        const step = steps.get(s);
        gateMapping(step, M0_KEYS.step, `${jp}.steps[${s}]`);
        const uses = wp.isMapping(step) ? step.find("uses") : undefined;
        if (uses && wp.isString(uses) && !uses.value.startsWith("./") && !REVIEWED_ACTIONS.has(uses.value))
          refuse(`${jp}.steps[${s}].uses`, uses, `${uses.value} has no reviewed mapping and no network lookup is allowed`);
      }
    }
  }
}

const template = parseErrors.length
  ? undefined
  : await wp.convertWorkflowTemplate(parsed.context, parsed.value, undefined, { errorPolicy: 0 });
const recorded = outputsPath ? JSON.parse(readFileSync(outputsPath, "utf8")) : undefined;

function evalExpr(text, context) {
  const lexer = new ex.Lexer(text);
  const tokens = lexer.lex();
  const expr = new ex.Parser(tokens.tokens, Object.keys(context), []).parse();
  return new ex.Evaluator(expr, ex.data.reviver ? toData(context) : toData(context)).evaluate();
}
function toData(v) {
  if (v === null) return new ex.data.Null();
  if (Array.isArray(v)) { const a = new ex.data.Array(); v.forEach((x) => a.add(toData(x))); return a; }
  if (typeof v === "object") { const d = new ex.data.Dictionary(); for (const [k, x] of Object.entries(v)) d.add(k, toData(x)); return d; }
  if (typeof v === "string") return new ex.data.StringData(v);
  if (typeof v === "number") return new ex.data.NumberData(v);
  if (typeof v === "boolean") return new ex.data.BooleanData(v);
  throw new Error(`unsupported context value ${typeof v}`);
}
function fromData(d) {
  if (d instanceof ex.data.Array) return d.values().map(fromData);
  if (d instanceof ex.data.Dictionary) return Object.fromEntries(d.pairs().map((p) => [p.key, fromData(p.value)]));
  return d.value ?? null;
}

const jobs = (template?.jobs ?? []).map((job) => {
  const out = {
    id: job.id.value,
    needs: (job.needs ?? []).map((n) => n.value),
    runs_on: job["runs-on"] && wp.isString(job["runs-on"]) ? job["runs-on"].value : null,
    steps: (job.steps ?? []).map((s) => ({
      id: s.id,
      name: s.name ? s.name.toString() : null,
      kind: s.run ? "run" : s.uses ? "uses" : "other",
      uses: s.uses ? s.uses.value : undefined,
      run: s.run ? s.run.toString() : undefined,
    })),
  };
  const matrix = job.strategy && wp.isMapping(job.strategy) ? job.strategy.find("matrix") : undefined;
  if (matrix && wp.isMapping(matrix) && matrix.count === 1) {
    const { key, value } = matrix.get(0);
    out.matrix = { key: key.toString(), expression: wp.isBasicExpression(value) ? value.expression : null };
    if (recorded && out.matrix.expression) {
      const values = fromData(evalExpr(out.matrix.expression, { needs: recorded }));
      out.matrix.cells = values.map((v) => ({ [out.matrix.key]: v }));
    }
  }
  return out;
});

console.log(JSON.stringify({
  workflow: basename(workflowPath),
  parser: "@actions/workflow-parser@0.3.62",
  expressions: "@actions/expressions@0.3.62",
  parse_errors: parseErrors,
  template_errors: (template?.errors ?? []).map((e) => e.Message),
  refusals,
  admitted: parseErrors.length === 0 && refusals.length === 0,
  triggers: template ? Object.keys(template.events) : [],
  jobs,
}, null, 2));
