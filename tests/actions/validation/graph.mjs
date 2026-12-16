// Offline reference graph for workflow validation.
//
// Starting from one root workflow in a stationary repository snapshot, this
// follows every literal `uses` reference that the injected document checker
// reports: local reusable workflows and local action metadata are read and
// checked in turn, reviewed external actions resolve to their recorded pins,
// and everything else becomes an explicit diagnostic. It never fetches,
// executes repository code or reads files that no reference names. A live
// repository that changes while it is read is out of scope; the final open
// still refuses symlinks and nonregular files.
import { createHash } from "node:crypto";
import { constants } from "node:fs";
import { lstat, open, realpath, stat } from "node:fs/promises";
import { join } from "node:path";

import { REVIEWED_ACTIONS } from "../spike/harness/admission.mjs";

/** Initial local test limits from the plan; no production limit changes. */
export const LIMITS = Object.freeze({
  depth: 10,
  references: 256,
  files: 32,
  fileBytes: 256 * 1024,
  totalBytes: 1024 * 1024,
  diagnostics: 100,
});

const DIAGNOSTIC_FIELDS = ["file", "line", "column", "path", "key", "kind", "code", "reason", "capability"];
const REFERENCE_FIELDS = ["kind", "ref", "file", "path", "line", "column"];
const KINDS = new Set(["invalid", "unsupported"]);
const REFERENCE_KINDS = new Set(["workflow", "action"]);
const SUPPLIED_TYPES = new Set(["string", "boolean", "number", "expression", "other"]);
const INPUT_NAME = /^[A-Za-z0-9_-]{1,100}$/;
const CALL_INPUTS = "workflows.call-inputs";
const CALL_SECRETS = "workflows.call-secrets";
const SECRET_NAME = /^[A-Za-z_][A-Za-z0-9_]*$/;
// Path and key for findings about a whole file that no reference points to,
// which only happens for the root.
const FILE_PATH = "$";
const WORKFLOW_NAME = /^[^/\\$@\0]+\.(?:yml|yaml)$/;
const REMOTE = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+(?:\/[^@\s]+)?@[^@\s]+$/;

function isWorkflowPath(parts) {
  return parts.length === 3 && parts[0] === ".github" && parts[1] === "workflows" && WORKFLOW_NAME.test(parts[2]);
}

/** Command or setup failure; maps to exit code 2. Messages never carry host paths. */
export class ValidationSetupError extends Error {
  constructor(code, reason) {
    super(reason);
    this.name = "ValidationSetupError";
    this.code = code;
  }
}

/**
 * Throw root_invalid unless `root` is spelled `.github/workflows/NAME.yml`
 * or `.yaml` relative to the repository, with a single file name segment.
 */
export function checkRootSpelling(root) {
  const parts = typeof root === "string" ? root.split("/") : [];
  if (!isWorkflowPath(parts)) throw new ValidationSetupError("root_invalid", "root must be .github/workflows/NAME.yml or .yaml relative to the repository");
}

/** Resolve the repository to a real directory or throw repository_invalid. */
export async function resolveRepository(repository) {
  try {
    if (typeof repository === "string" && repository !== "" && (await stat(repository)).isDirectory()) return await realpath(repository);
  } catch {
    // Reported below without the host error, which would name the path.
  }
  throw new ValidationSetupError("repository_invalid", "repository must be an existing directory");
}

/**
 * Validate the reference graph of one root workflow.
 *
 * `checkDocument(file, bytes, kind)` is document.mjs's checker: `file` is a
 * repository-relative POSIX path, `bytes` the original Buffer and `kind`
 * "workflow" or "action". It must return { diagnostics, references, callable }
 * and may add `inputs` declarations and per-reference `with` details, which
 * enable the reusable-call input checks.
 *
 * Returns { version: 1, status, executable: false, files, pins, diagnostics }
 * with files sorted by path, pins by reference and diagnostics by location.
 * Throws ValidationSetupError for a misspelled root, a missing repository,
 * or a checker that throws or breaks its contract.
 */
export async function validateRepository({ repository, root, checkDocument }) {
  checkRootSpelling(root);
  if (typeof checkDocument !== "function") throw new ValidationSetupError("checker_missing", "checkDocument is not a function");
  const repo = await resolveRepository(repository);
  const graph = new Graph(repo, root, checkDocument);
  await graph.run();
  return graph.report();
}

class Graph {
  constructor(repo, root, checkDocument) {
    this.repo = repo;
    this.root = root;
    this.checkDocument = checkDocument;
    this.files = new Map(); // file -> { sha256, bytes }
    this.totalBytes = 0;
    this.documents = new Map(); // kind\0file -> checked document
    this.pins = new Map();
    this.diagnostics = new Map(); // dedupe key -> diagnostic
    this.referenceCount = 0;
    this.stopped = false;
  }

  async run() {
    const rootRef = { file: this.root, line: 1, column: 1, path: FILE_PATH };
    const where = await inspect(this.repo, this.root.split("/"));
    if (where.state !== "file") return this.addFileState(rootRef, where.state, this.root, "validation.snapshot");
    const doc = await this.load(this.root, "workflow", rootRef, "validation.snapshot");
    if (!doc) return;
    const key = docKey("workflow", this.root);
    await this.visit(doc, 0, new Set([key]));
  }

  async visit(doc, depth, active) {
    for (const ref of doc.references) {
      if (this.stopped) return;
      this.referenceCount += 1;
      if (this.referenceCount > LIMITS.references) {
        this.add(ref, "invalid", "reference_limit", `more than ${LIMITS.references} references in the graph, counting repeats`, "validation.limits");
        this.stopped = true;
        return;
      }
      const target = classify(ref);
      if (target.diagnostic) {
        const [kind, code, reason, capability] = target.diagnostic;
        this.add(ref, kind, code, reason, capability);
        continue;
      }
      if (target.pin) {
        this.pins.set(ref.ref, target.pin);
        continue;
      }
      const capability = ref.kind === "workflow" ? "workflows.local-reference" : "actions.local-reference";
      const file = await this.locate(ref, target, capability);
      if (!file) continue;
      const key = docKey(ref.kind, file);
      if (active.has(key)) {
        this.add(ref, "invalid", "reference_cycle", `${ref.ref} calls back into ${file}, which is already on the reference path`, capability);
        continue;
      }
      if (depth + 1 > LIMITS.depth) {
        this.add(ref, "invalid", "depth_limit", `${ref.ref} would exceed ${LIMITS.depth} levels of local dependencies`, "validation.limits");
        continue;
      }
      const child = await this.load(file, ref.kind, ref, capability);
      if (!child) continue;
      if (ref.kind === "workflow" && !child.callable) {
        this.add(ref, "invalid", "workflow_not_callable", `${file} does not declare on.workflow_call`, capability);
      } else if (ref.kind === "workflow") {
        this.checkInputs(ref, child, file);
        this.checkSecrets(ref, child, file);
      }
      active.add(key);
      await this.visit(child, depth + 1, active);
      active.delete(key);
    }
  }

  /**
   * Compare one call's supplied inputs with the callee's declarations, as the
   * pinned parser's convertWorkflowJobInputs does: names match
   * case-insensitively, a missing required input is reported at the caller's
   * uses and an undeclared one at its key. A boolean or number input given a
   * literal of another type is also refused; expressions are never evaluated,
   * and a string input accepts any scalar because GitHub's conversion of
   * typed literals to strings is not established offline.
   * Skipped when either side lacks static input details.
   */
  checkInputs(ref, child, file) {
    if (!Array.isArray(ref.with) || !Array.isArray(child.inputs)) return;
    const declared = new Map(child.inputs.map((i) => [i.name.toLowerCase(), i]));
    const supplied = new Set(ref.with.map((w) => w.name.toLowerCase()));
    for (const [lower, input] of declared) {
      if (input.required && !supplied.has(lower))
        this.add(ref, "invalid", "input_required", `${file} requires input ${inputName(input.name)}, which this call does not provide`, CALL_INPUTS);
    }
    for (const w of ref.with) {
      const at = { file: ref.file, line: w.line, column: w.column, path: w.path };
      const input = declared.get(w.name.toLowerCase());
      if (!input) this.add(at, "invalid", "input_unknown", `${file} does not declare input ${inputName(w.name)}`, CALL_INPUTS);
      else if ((input.type === "boolean" || input.type === "number") && w.type !== "expression" && w.type !== input.type)
        this.add(at, "invalid", "input_type", `input ${inputName(w.name)} of ${file} requires a ${input.type} value`, CALL_INPUTS);
    }
  }

  /**
   * Compare one call's passed secrets with the callee's declarations, as the
   * pinned parser's convertWorkflowJobSecrets does: `inherit` is not checked,
   * names match case-insensitively, a missing required secret is reported at
   * the caller's uses and an undeclared one at its key.
   * Skipped when either side lacks static secret details.
   */
  checkSecrets(ref, child, file) {
    if (!Array.isArray(ref.secrets) || !Array.isArray(child.secrets)) return;
    const declared = new Map(child.secrets.map((x) => [x.name.toLowerCase(), x]));
    const passed = new Set(ref.secrets.map((x) => x.name.toLowerCase()));
    for (const [lower, secret] of declared) {
      if (secret.required && !passed.has(lower))
        this.add(ref, "invalid", "secret_required", `${file} requires secret ${secretName(secret.name)}, which this call does not pass`, CALL_SECRETS);
    }
    for (const x of ref.secrets) {
      if (!declared.has(x.name.toLowerCase()))
        this.add({ file: ref.file, line: x.line, column: x.column, path: x.path }, "invalid", "secret_unknown", `${file} does not declare secret ${secretName(x.name)}`, CALL_SECRETS);
    }
  }

  /** Find the file a local reference names, or report why it cannot be used. */
  async locate(ref, target, capability) {
    if (ref.kind === "workflow") {
      const where = await inspect(this.repo, target.segments);
      if (where.state === "missing") {
        this.add(ref, "invalid", "workflow_not_found", `${ref.ref} does not exist in the repository`, capability);
        return null;
      }
      if (where.state !== "file") return this.addFileState(ref, where.state, ref.ref, capability);
      return target.segments.join("/");
    }
    const dir = await inspect(this.repo, target.segments);
    if (dir.state === "missing" || dir.state === "file") {
      this.add(ref, "invalid", "action_not_found", `${ref.ref} is not a directory in the repository`, capability);
      return null;
    }
    if (dir.state !== "directory") return this.addFileState(ref, dir.state, ref.ref, capability);
    const candidates = [];
    for (const name of ["action.yml", "action.yaml"]) {
      const segments = [...target.segments, name];
      const where = await inspect(this.repo, segments);
      if (where.state !== "missing") candidates.push({ file: segments.join("/"), where });
    }
    if (candidates.length === 0) {
      this.add(ref, "invalid", "action_not_found", `${ref.ref} has no action.yml or action.yaml`, capability);
      return null;
    }
    if (candidates.length > 1) {
      this.add(ref, "invalid", "action_metadata_ambiguous", `${ref.ref} has both action.yml and action.yaml`, capability);
      return null;
    }
    const [{ file, where }] = candidates;
    if (where.state !== "file") return this.addFileState(ref, where.state, file, capability);
    return file;
  }

  /** Read, digest and check one file once per kind, within the file and byte limits. */
  async load(file, kind, at, capability) {
    const key = docKey(kind, file);
    if (this.documents.has(key)) return this.documents.get(key);
    let bytes = this.files.get(file)?.data;
    if (!bytes) {
      if (this.files.size >= LIMITS.files) {
        this.add(at, "invalid", "file_limit", `reading ${file} would exceed ${LIMITS.files} files`, "validation.limits");
        return null;
      }
      const read = await readRegular(join(this.repo, ...file.split("/")), LIMITS.fileBytes, LIMITS.totalBytes - this.totalBytes);
      if (read.state === "over_budget") {
        this.add(at, "invalid", "total_bytes_limit", `reading ${file} would exceed ${LIMITS.totalBytes} bytes in total`, "validation.limits");
        return null;
      }
      if (read.state !== "file") {
        this.addFileState(at, read.state, file, capability);
        return null;
      }
      bytes = read.data;
      this.totalBytes += bytes.length;
      this.files.set(file, { data: bytes, sha256: createHash("sha256").update(bytes).digest("hex") });
    }
    let result;
    try {
      result = await this.checkDocument(file, Buffer.from(bytes), kind);
    } catch {
      throw new ValidationSetupError("checker_failed", `the document checker failed on ${file}`);
    }
    const doc = checkResult(file, kind, result);
    for (const d of doc.diagnostics) this.put(d);
    this.documents.set(key, doc);
    return doc;
  }

  addFileState(at, state, name, capability) {
    const [code, reason] = {
      missing: ["file_not_found", `${name} does not exist in the repository`],
      symlink: ["path_symlink", `${name} passes through a symbolic link`],
      nonregular: ["file_not_regular", `${name} is not a regular file`],
      directory: ["file_not_regular", `${name} is not a regular file`],
      file: ["file_not_regular", `${name} is not a directory`],
      too_large: ["file_too_large", `${name} exceeds ${LIMITS.fileBytes} bytes`],
      unreadable: ["file_unreadable", `${name} cannot be read`],
    }[state];
    this.add(at, "invalid", code, reason, capability);
    return null;
  }

  add(at, kind, code, reason, capability) {
    this.put({ file: at.file, line: at.line, column: at.column, path: at.path, key: keyOf(at.path), kind, code, reason, capability });
  }

  put(d) {
    const normalized = Object.fromEntries(DIAGNOSTIC_FIELDS.map((f) => [f, d[f]]));
    this.diagnostics.set(JSON.stringify(normalized), normalized);
  }

  report() {
    const all = [...this.diagnostics.values()].sort(compareDiagnostics);
    const status = all.some((d) => d.kind === "invalid") ? "invalid" : all.length ? "unsupported" : "valid";
    let diagnostics = all;
    if (all.length > LIMITS.diagnostics) {
      const kept = all.slice(0, LIMITS.diagnostics - 1);
      const dropped = all.slice(LIMITS.diagnostics - 1);
      diagnostics = [...kept, {
        file: this.root, line: 1, column: 1, path: FILE_PATH, key: FILE_PATH,
        kind: dropped.some((d) => d.kind === "invalid") ? "invalid" : "unsupported",
        code: "diagnostic_limit",
        reason: `${dropped.length} more diagnostics omitted after the first ${kept.length}`,
        capability: "validation.limits",
      }];
    }
    return {
      version: 1,
      status,
      executable: false,
      files: [...this.files].sort(([a], [b]) => cmp(a, b)).map(([file, { sha256, data }]) => ({ file, sha256, bytes: data.length })),
      pins: [...this.pins].sort(([a], [b]) => cmp(a, b)).map(([ref, commit]) => ({ ref, commit })),
      diagnostics,
    };
  }
}

/**
 * Decide what a literal reference points to without touching the disk.
 * Returns { pin }, { segments } for a local target, or { diagnostic }.
 */
function classify({ kind, ref }) {
  const local = kind === "workflow" ? "workflows.local-reference" : "actions.local-reference";
  const invalid = (code, reason) => ({ diagnostic: ["invalid", code, reason, local] });
  if (ref.includes("${{")) return { diagnostic: ["unsupported", "uses_dynamic", `${ref} is computed by an expression; only literal references are supported`, "actions.dynamic-reference"] };
  if (ref.startsWith("docker://")) {
    if (kind === "workflow") return invalid("uses_malformed", `${ref} is not a workflow reference`);
    return { diagnostic: ["unsupported", "action_docker", `${ref} needs Docker image actions`, "actions.docker"] };
  }
  if (ref.includes("\\")) return invalid("path_backslash", `${ref} contains a backslash`);
  if (ref.startsWith("/")) return invalid("path_absolute", `${ref} is an absolute path`);
  if (ref.startsWith("./")) return localTarget(kind, ref, invalid);
  if (ref.startsWith(".")) return invalid("path_escape", `${ref} is not a ./ path below the repository root`);
  if (REMOTE.test(ref)) {
    if (kind === "workflow") {
      const path = ref.slice(0, ref.indexOf("@")).split("/").slice(2);
      if (!isWorkflowPath(path)) return invalid("workflow_path_invalid", "job uses must name OWNER/REPO/.github/workflows/NAME.yml or .yaml followed by @REF");
      return { diagnostic: ["unsupported", "workflow_remote", `${ref} is a remote reusable workflow`, "workflows.remote-reusable"] };
    }
    const pin = REVIEWED_ACTIONS.get(ref);
    if (pin) return { pin };
    return { diagnostic: ["unsupported", "action_unreviewed", `${ref} has no reviewed pin and no network lookup is allowed`, "actions.remote.unreviewed"] };
  }
  return invalid("uses_malformed", `${ref} is neither a ./ path nor OWNER/REPO@REF`);
}

function localTarget(kind, ref, invalid) {
  const rest = ref.slice(2);
  if (rest.includes("$")) return invalid("path_expansion", `${ref} contains $, which is never expanded in a local path`);
  if (rest.includes("@")) return invalid("local_version", `${ref} is local and cannot name a version`);
  if (/[\0-\x1f]/.test(rest)) return invalid("path_invalid", `${ref} contains a control character`);
  const segments = rest === "" ? [] : rest.split("/");
  if (segments.includes("..")) return invalid("path_escape", `${ref} contains ..`);
  if (segments.some((s) => s === "" || s === ".")) return invalid("path_empty_segment", `${ref} contains an empty or . path segment`);
  if (kind === "workflow" && !isWorkflowPath(segments))
    return invalid("workflow_path_invalid", `${ref} is not ./.github/workflows/NAME.yml or .yaml`);
  return { segments };
}

/**
 * Walk a repository-relative path with lstat, refusing symlinks and
 * non-directories along the way. Returns { state } where state is file,
 * directory, nonregular, symlink, missing or unreadable.
 */
async function inspect(repo, segments) {
  let current = repo;
  for (let i = 0; i < segments.length; i++) {
    current = join(current, segments[i]);
    let st;
    try {
      st = await lstat(current);
    } catch (e) {
      return { state: e.code === "ENOENT" || e.code === "ENOTDIR" ? "missing" : "unreadable" };
    }
    if (st.isSymbolicLink()) return { state: "symlink" };
    const last = i === segments.length - 1;
    if (!last && !st.isDirectory()) return { state: "missing" };
    if (last) return { state: st.isFile() ? "file" : st.isDirectory() ? "directory" : "nonregular" };
  }
  return { state: "directory" };
}

/**
 * Read a regular file whose size is at most `limit` bytes and at most the
 * `remaining` total budget. Both limits are checked against the open file's
 * size before anything is allocated or read, so a refused file costs one
 * stat. Returns { state: "file", data } or a refusal state; too_large wins
 * over over_budget. O_NOFOLLOW and O_NONBLOCK keep a swapped-in link or FIFO
 * from being followed or blocking the read.
 */
async function readRegular(path, limit, remaining) {
  let handle;
  try {
    handle = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  } catch (e) {
    if (e.code === "ELOOP") return { state: "symlink" };
    if (e.code === "ENOENT" || e.code === "ENOTDIR") return { state: "missing" };
    return { state: "unreadable" };
  }
  try {
    const st = await handle.stat();
    if (!st.isFile()) return { state: "nonregular" };
    if (st.size > limit) return { state: "too_large" };
    if (st.size > remaining) return { state: "over_budget" };
    // One spare byte detects a file that grew after the stat without reading
    // more than that byte. A size mismatch either way is refused rather than
    // accepting partial or unchecked bytes; the snapshot must be stationary.
    const buffer = Buffer.alloc(st.size + 1);
    let length = 0;
    while (length < buffer.length) {
      const { bytesRead } = await handle.read(buffer, length, buffer.length - length, length);
      if (bytesRead === 0) break;
      length += bytesRead;
    }
    if (length !== st.size) return { state: "unreadable" };
    return { state: "file", data: buffer.subarray(0, length) };
  } catch {
    return { state: "unreadable" };
  } finally {
    await handle.close();
  }
}

/** Validate a checkDocument result against the agreed interface. */
function checkResult(file, kind, result) {
  const fail = (what) => {
    throw new ValidationSetupError("checker_contract", `the document checker returned ${what} for ${file}`);
  };
  if (!result || typeof result !== "object") fail("no result object");
  const { diagnostics, references, callable, inputs, secrets } = result;
  if (!Array.isArray(diagnostics) || !Array.isArray(references)) fail("non-array diagnostics or references");
  if (typeof callable !== "boolean") fail("a non-boolean callable");
  for (const d of diagnostics) {
    if (!d || typeof d !== "object") fail("a non-object diagnostic");
    if (d.file !== file) fail("a diagnostic for another file");
    if (!KINDS.has(d.kind)) fail("an unknown diagnostic kind");
    for (const f of DIAGNOSTIC_FIELDS) {
      const v = d[f];
      const ok = f === "line" || f === "column" ? Number.isInteger(v) && v >= 1 : typeof v === "string" && v !== "";
      if (!ok) fail(`an invalid diagnostic ${f}`);
    }
  }
  for (const r of references) {
    if (!r || typeof r !== "object") fail("a non-object reference");
    if (r.file !== file) fail("a reference from another file");
    if (!REFERENCE_KINDS.has(r.kind)) fail("an unknown reference kind");
    for (const f of REFERENCE_FIELDS) {
      const v = r[f];
      const ok = f === "line" || f === "column" ? Number.isInteger(v) && v >= 1 : typeof v === "string" && v !== "";
      if (!ok) fail(`an invalid reference ${f}`);
    }
  }
  // Input details are optional so a checker without them still works; when
  // present they must be well formed, because the graph reports from them.
  if (inputs !== undefined) {
    if (!Array.isArray(inputs)) fail("non-array inputs");
    for (const i of inputs) {
      const ok = i && typeof i.name === "string" && i.name !== "" && typeof i.required === "boolean" && (i.type === null || typeof i.type === "string");
      if (!ok) fail("an invalid input declaration");
    }
  }
  if (secrets !== undefined) {
    if (!Array.isArray(secrets)) fail("non-array secrets");
    for (const x of secrets) {
      if (!x || typeof x.name !== "string" || x.name === "" || typeof x.required !== "boolean") fail("an invalid secret declaration");
    }
  }
  for (const r of references) {
    if (r.secrets === undefined || r.secrets === "inherit") continue;
    if (r.kind !== "workflow" || !Array.isArray(r.secrets)) fail("invalid passed secrets");
    for (const x of r.secrets) {
      const ok = x && typeof x.name === "string" && x.name !== "" && typeof x.path === "string" && x.path !== ""
        && Number.isInteger(x.line) && x.line >= 1 && Number.isInteger(x.column) && x.column >= 1
        && typeof x.source === "string" && SECRET_NAME.test(x.source);
      if (!ok) fail("an invalid passed secret");
    }
  }
  for (const r of references) {
    if (r.with === undefined) continue;
    if (r.kind !== "workflow" || !Array.isArray(r.with)) fail("invalid supplied inputs");
    for (const w of r.with) {
      const ok = w && typeof w.name === "string" && w.name !== "" && typeof w.path === "string" && w.path !== ""
        && Number.isInteger(w.line) && w.line >= 1 && Number.isInteger(w.column) && w.column >= 1 && SUPPLIED_TYPES.has(w.type);
      if (!ok) fail("an invalid supplied input");
    }
  }
  const ordered = references
    .map((r) => {
      const out = Object.fromEntries(REFERENCE_FIELDS.map((f) => [f, r[f]]));
      if (r.with !== undefined) out.with = r.with.map(({ name, path, line, column, type }) => ({ name, path, line, column, type }));
      if (r.secrets === "inherit") out.secrets = "inherit";
      else if (r.secrets !== undefined) out.secrets = r.secrets.map(({ name, path, line, column, source }) => ({ name, path, line, column, source }));
      return out;
    })
    .sort((a, b) => a.line - b.line || a.column - b.column || cmp(a.path, b.path));
  return {
    diagnostics,
    references: ordered,
    callable: kind === "workflow" && callable,
    inputs: inputs?.map(({ name, required, type }) => ({ name, required, type })),
    secrets: secrets?.map(({ name, required }) => ({ name, required })),
  };
}

const docKey = (kind, file) => `${kind}\0${file}`;
const inputName = (name) => (INPUT_NAME.test(name) ? name : "with an unusual name");
const secretName = (name) => (SECRET_NAME.test(name) && name.length <= 100 ? name : "with an unusual name");
const cmp = (a, b) => (a < b ? -1 : a > b ? 1 : 0);

/** Last mapping key of a logical path: jobs.a.steps[0].uses -> uses. */
function keyOf(path) {
  if (path === FILE_PATH) return FILE_PATH;
  const last = path.split(".").at(-1).replace(/\[\d+\]$/, "");
  return last === "" ? FILE_PATH : last;
}

function compareDiagnostics(a, b) {
  return cmp(a.file, b.file) || a.line - b.line || a.column - b.column || cmp(a.path, b.path)
    || cmp(a.code, b.code) || cmp(a.kind, b.kind) || cmp(a.reason, b.reason) || cmp(a.key, b.key) || cmp(a.capability, b.capability);
}
