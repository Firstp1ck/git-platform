// Offline static check of one workflow or action document.
//
// Order matters: the strict yaml guard runs first and the pinned GitHub
// parser only sees documents that passed it, because the parser expands
// aliases without a budget. Results describe a static profile only; they
// never authorize, schedule or execute anything.
import { registerHooks } from "node:module";
import { checkProfile } from "./profile.mjs";
import { guardDocument, keyOfPath, locate, parentPath } from "./yaml.mjs";

// Messages for a mapping without the keys that identify its form: the
// parser's ambiguity between forms, and conversion's step check.
const FORM = /^(There's not enough info to determine what you meant\. |Expected one of uses or run to be defined$)/;

export const PARSER = "@actions/workflow-parser@0.3.62";
export const MAX_DIAGNOSTICS = 100;
const MAX_PARSER_ERRORS = 500;
const TRY_CONVERSION = 1; // ErrorPolicy.TryConversion: convert even after parse errors so all errors accumulate.
const PARSER_PACKAGE = "/node_modules/@actions/workflow-parser/";

let engine;

/**
 * Load the pinned parser once. The published package imports its workflow
 * and action schemas without an import attribute, which Node rejects, so a
 * narrow hook adds `type: json` for that package's JSON files only.
 */
function loadEngine() {
  if (!engine) {
    registerHooks({
      load(url, context, nextLoad) {
        if (url.endsWith(".json") && url.includes(PARSER_PACKAGE) && !context.importAttributes?.type)
          return nextLoad(url, { ...context, importAttributes: { ...context.importAttributes, type: "json" } });
        return nextLoad(url, context);
      },
    });
    engine = Promise.all([import("@actions/workflow-parser"), import("@actions/workflow-parser/actions/index")])
      .then(([wp, actions]) => ({ wp, actions }));
  }
  return engine;
}

const IDENT = /^[A-Za-z_][A-Za-z0-9_-]{0,63}$/;
const quoted = (raw, prefix) => {
  const m = new RegExp(`^${prefix}'([^']*)'`).exec(raw);
  return m && IDENT.test(m[1]) ? m[1] : undefined;
};

/**
 * Translate one parser message into a fixed diagnostic. Messages are never
 * copied, because they can quote document values; only schema or context
 * identifiers are kept. Returns undefined for dependency-graph messages,
 * which the profile reports at the exact `needs` entry instead.
 */
function classify(raw, isKey, kind) {
  const schema = `${kind}.schema`;
  if (/depends on unknown job|creates a cycle in the dependency graph|at least one job with no dependencies/.test(raw)) return undefined;
  if (/ is already defined$/.test(raw)) return ["duplicate-key", "key is already defined in this mapping (keys compare case-insensitively)", schema];
  if (raw.startsWith("Unexpected value '"))
    return isKey ? ["unknown-key", "key is not defined by the schema at this position", schema] : ["invalid-value", "value is not allowed by the schema at this position", schema];
  // The ambiguity message lists distinguishing keys that depend on parser
  // flags, so the reason names the forms instead (see formReason).
  if (FORM.test(raw)) return ["missing-key", "mapping lacks the keys that identify its form", schema];
  const missing = /^Required property is missing: ([A-Za-z0-9_-]{1,64})$/.exec(raw);
  if (missing) return ["missing-key", `required key ${missing[1]} is missing`, schema];
  if (raw.startsWith("Unrecognized named-value")) {
    const name = quoted(raw, "Unrecognized named-value: ");
    return ["expression-context", name ? `context ${name} is not available in this expression` : "context is not available in this expression", "expression.contexts"];
  }
  if (raw.startsWith("Unrecognized function")) {
    const name = quoted(raw, "Unrecognized function: ");
    return ["expression-function", name ? `function ${name} is not available in this expression` : "function is not available in this expression", "expression.functions"];
  }
  if (/^(Unexpected symbol|Unexpected end of expression|Exceeded max expression|Too few parameters|Too many parameters|Even number of parameters|The expression is not closed)/.test(raw))
    return ["expression-syntax", "expression is not valid", "expression.syntax"];
  if (raw.startsWith("A template expression is not allowed")) return ["expression-not-allowed", "expressions are not allowed at this position", "expression.contexts"];
  if (/was not expected|^Unexpected type|^Expected a /.test(raw)) return ["invalid-type", "value has the wrong YAML type for this position", schema];
  if (/^Step references unknown step ID|cannot reference itself/.test(raw)) return ["unknown-step", "expression refers to a step that is not defined before it", "expression.steps"];
  return ["schema", "document does not match the schema at this position", schema];
}

/** Fixed reason for a mapping whose form the parser could not identify, by position. */
function formReason(path) {
  const parent = parentPath(path);
  if (parent === "jobs") return "job needs runs-on and steps, or uses";
  if (/\[\d+\]$/.test(path) && keyOfPath(parent) === "steps") return "step needs run or uses";
  return undefined;
}

const LOCATED = /\(Line: (\d+), Col: (\d+)\): ([\s\S]*)$/;

async function runParser(file, guard, kind) {
  const { wp, actions } = await loadEngine();
  const raw = [];
  const fromContext = (errors) => {
    for (const e of errors) raw.push({ message: e.rawMessage ?? String(e.message), line: e.range?.start?.line, column: e.range?.start?.column });
  };
  try {
    const trace = new wp.NoOperationTraceWriter();
    const input = { name: file, content: guard.parserText };
    const parsed = kind === "workflow" ? wp.parseWorkflow(input, trace) : actions.parseAction(input, trace);
    const parsedCount = parsed.context.errors.count;
    if (parsed.value !== undefined) {
      if (kind === "workflow") {
        const template = await wp.convertWorkflowTemplate(parsed.context, parsed.value, undefined, { errorPolicy: TRY_CONVERSION });
        for (const e of template.errors ?? []) {
          const m = LOCATED.exec(e.Message ?? "");
          raw.push(m ? { message: m[3], line: Number(m[1]), column: Number(m[2]) } : { message: String(e.Message ?? "") });
        }
      } else {
        actions.convertActionTemplate(parsed.context, parsed.value, { errorPolicy: TRY_CONVERSION });
      }
    }
    // Conversion of workflows repeats parse errors in template.errors;
    // action conversion appends to the context instead.
    fromContext(kind === "workflow" ? parsed.context.errors.getErrors().slice(0, parsedCount) : parsed.context.errors.getErrors());
  } catch {
    return [{ line: 1, column: 1, path: "$", kind: "invalid", code: "parser-failure", reason: "the pinned parser could not process this document", capability: `${kind}.schema` }];
  }
  const out = [];
  for (const r of raw.slice(0, MAX_PARSER_ERRORS)) {
    const where = r.line ? locate(guard, r.line, r.column) : { path: "$", isKey: false };
    const c = classify(r.message, where.isKey, kind);
    if (!c) continue;
    // A missing property belongs to the mapping, which starts where its first key does.
    const path = c[0] === "missing-key" && where.isKey ? parentPath(where.path) : where.path;
    const ambiguous = FORM.test(r.message);
    const reason = ambiguous ? formReason(path) ?? c[1] : c[1];
    out.push({ line: r.line || 1, column: r.column || 1, path, kind: "invalid", code: c[0], reason, capability: c[2], unlocated: !r.line, ambiguous });
  }
  // A message without a location is only useful when nothing else explains the failure.
  return out.some((d) => !d.unlocated) ? out.filter((d) => !d.unlocated) : out;
}

/**
 * Statically check one repository document against the pinned GitHub parser
 * and the local profile.
 *
 * @param {string} file repository-relative path, used only for reporting
 * @param {Buffer|Uint8Array} bytes original document bytes
 * @param {"workflow"|"action"} kind document schema
 * @returns {Promise<{diagnostics: object[], references: object[], callable: boolean, inputs: object[], secrets: object[]}>}
 *   diagnostics are sorted and capped at MAX_DIAGNOSTICS; references list every
 *   literal `uses` (local or remote) without checking availability, and a
 *   workflow reference adds `with` ({name, path, line, column, type} per
 *   supplied input, or undefined when the names are not static); callable is
 *   true for a workflow with a workflow_call trigger; inputs lists its
 *   declared inputs as {name, required, type} and secrets lists its declared
 *   secrets as {name, required}.
 * @throws {TypeError} on arguments outside the contract
 */
export async function checkDocument(file, bytes, kind) {
  if (typeof file !== "string" || file.length === 0) throw new TypeError("file must be a non-empty repository-relative path");
  if (!(bytes instanceof Uint8Array)) throw new TypeError("bytes must be a Buffer");
  if (kind !== "workflow" && kind !== "action") throw new TypeError("kind must be 'workflow' or 'action'");

  const guard = guardDocument(bytes);
  let profile = { diagnostics: [], references: [], callable: false, inputs: [], secrets: [] };
  if (guard.safe) profile = checkProfile(guard, kind, file);
  const parserRuns = guard.safe && !guard.diagnostics.some((d) => d.kind === "invalid");
  const parserDiagnostics = parserRuns ? await runParser(file, guard, kind) : [];

  // The parser's report of a mapping without an identifiable form already
  // covers the profile's missing steps on that mapping.
  const ambiguousPaths = new Set(parserDiagnostics.filter((d) => d.ambiguous).map((d) => d.path));
  const profileDiagnostics = profile.diagnostics.filter((d) => !(d.code === "missing-key" && ambiguousPaths.has(d.path)));
  const invalidPaths = new Set([...guard.diagnostics, ...parserDiagnostics, ...profileDiagnostics].filter((d) => d.kind === "invalid").map((d) => d.path));
  const all = [];
  for (const d of [...guard.diagnostics, ...parserDiagnostics, ...profileDiagnostics]) {
    // Without the parser, an unlisted key may be invalid rather than merely
    // unsupported, so only keys known to the GitHub schema are named.
    if (d.known === false && !parserRuns) continue;
    if (d.kind === "unsupported" && invalidPaths.has(d.path)) continue;
    all.push({ file, line: d.line, column: d.column, path: d.path, key: keyOfPath(d.path), kind: d.kind, code: d.code, reason: d.reason, capability: d.capability });
  }
  all.sort((a, b) => a.line - b.line || a.column - b.column || cmp(a.code, b.code) || cmp(a.path, b.path) || cmp(a.reason, b.reason));
  // Parsing and conversion report one expression fault at slightly
  // different columns; keep the first per line, code and path.
  const seen = new Set();
  const merged = all.filter((d) => {
    const id = `${d.line}\u0000${d.code}\u0000${d.path}`;
    if (seen.has(id)) return false;
    seen.add(id);
    return true;
  });
  return { diagnostics: cap(merged, file), references: profile.references, callable: profile.callable, inputs: profile.inputs, secrets: profile.secrets };
}

const cmp = (a, b) => (a < b ? -1 : a > b ? 1 : 0);

function cap(diagnostics, file) {
  if (diagnostics.length <= MAX_DIAGNOSTICS) return diagnostics;
  const kept = diagnostics.slice(0, MAX_DIAGNOSTICS - 1);
  const rest = diagnostics.slice(MAX_DIAGNOSTICS - 1);
  kept.push({
    file, line: rest[0].line, column: rest[0].column, path: "$", key: "$",
    kind: rest.some((d) => d.kind === "invalid") ? "invalid" : "unsupported",
    code: "diagnostic-limit", reason: `${rest.length} further diagnostics omitted`, capability: "limits.diagnostics",
  });
  return kept;
}
