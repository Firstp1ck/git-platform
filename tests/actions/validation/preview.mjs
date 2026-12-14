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

function parseWorkflowPreview(file, bytes, isRoot, triggers, runnerPools, jobs) {
  const guard = guardDocument(bytes, file);
  if (!guard.doc || !isMap(deref(guard.doc, guard.doc.contents))) return;
  const doc = guard.doc;
  const root = deref(doc, doc.contents);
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
          }
        }
        jobs.push({ file, id: jobId, runs_on: runsOn, uses });
      }
    }
  }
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

  for (const entry of report.files) {
    const isWorkflow = checkedWorkflows.has(entry.file);
    const isAction = checkedActions.has(entry.file);
    const bytes = await readFile(join(repoDir, ...entry.file.split("/")));

    if (isWorkflow) {
      parseWorkflowPreview(entry.file, bytes, entry.file === rootPath, triggers, runnerPools, jobs);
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
      jobs,
      local_dependencies: localDeps,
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
    const checkedActions = new Set();
    const localRefMap = new Map();

    const recordingChecker = async (file, bytes, kind) => {
      if (kind === "workflow") checkedWorkflows.add(file);
      else if (kind === "action") checkedActions.add(file);
      const checked = await baseChecker(file, bytes, kind);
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
    const diagnostics = extraDiagnostics.length > 0 ? [...report.diagnostics, ...extraDiagnostics] : report.diagnostics;
    const status =
      extraDiagnostics.length > 0 && report.status !== "invalid"
        ? "invalid"
        : report.status;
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
