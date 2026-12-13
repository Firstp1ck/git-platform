// Controller-side M0 parse and admission check.
//
// Usage: node parse.mjs <node_modules dir> <workflow.yml> [recorded-outputs.json]
//
// Parses and converts one workflow with the pinned @actions/workflow-parser,
// applies the shared M0 admission gate (admission.mjs) and, when recorded
// outputs are given, evaluates each job's matrix expression with the pinned
// @actions/expressions evaluator. Prints one JSON document. It never
// executes workflow content.
import { readFileSync } from "node:fs";
import { basename } from "node:path";
import { EXPRESSIONS, PARSER, admit, loadEngine } from "./admission.mjs";

const [modulesDir, workflowPath, outputsPath] = process.argv.slice(2);
if (!modulesDir || !workflowPath) {
  console.error("usage: node parse.mjs <node_modules> <workflow.yml> [recorded-outputs.json]");
  process.exit(2);
}
const { wp, ex } = await loadEngine(modulesDir);
const content = readFileSync(workflowPath, "utf8");
const gate = await admit(wp, basename(workflowPath), content);
const template = gate.template;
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
  parser: PARSER,
  expressions: EXPRESSIONS,
  parse_errors: gate.parse_errors,
  template_errors: gate.template_errors,
  refusals: gate.refusals,
  admitted: gate.admitted,
  triggers: template ? Object.keys(template.events) : [],
  jobs,
}, null, 2));
