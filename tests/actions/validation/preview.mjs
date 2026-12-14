// Bounded workflow validation + M1 preview helper.
//
//   node tests/actions/validation/preview.mjs REPOSITORY .github/workflows/ci.yml
//
// Reuses validate.mjs / graph.mjs / document.mjs / yaml.mjs unchanged and appends
// a deterministic `preview` summary (triggers, runner pools, jobs, local dependency
// files, limits, default permissions ceiling) for Django M1 validation/approval.
// Nothing is executed, fetched, or approved; `executable` is always false.
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { isMap, isScalar, isSeq } from "yaml";

import { LIMITS, ValidationSetupError, checkRootSpelling, resolveRepository, validateRepository } from "./graph.mjs";
import { loadChecker } from "./validate.mjs";
import { LIMITS as YAML_LIMITS, deref, guardDocument } from "./yaml.mjs";

function extractRootPreview(rootPath, bytes, report) {
  const triggers = new Set();
  const runnerPools = new Set();
  const jobs = [];
  const guard = guardDocument(bytes, rootPath);
  if (guard.doc && isMap(deref(guard.doc, guard.doc.contents))) {
    const doc = guard.doc;
    const root = deref(doc, doc.contents);
    for (const pair of root.items) {
      const key = isScalar(pair.key) ? String(pair.key.value ?? "") : "";
      const val = deref(doc, pair.value);
      if (key === "on") {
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
            if (fk === "runs-on" && isScalar(fv) && typeof fv.value === "string" && fv.value) {
              runsOn = fv.value;
              runnerPools.add(fv.value);
            } else if (fk === "uses" && isScalar(fv) && typeof fv.value === "string" && fv.value) {
              uses = fv.value;
            }
          }
          jobs.push({ id: jobId, runs_on: runsOn, uses });
        }
      }
    }
  }
  jobs.sort((a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
  const localDependencies = report.files
    .filter((f) => f.file !== rootPath)
    .map((f) => ({
      file: f.file,
      sha256: f.sha256,
      bytes: f.bytes,
      kind: f.file.startsWith(".github/workflows/") ? "local_workflow" : "local_action",
    }));

  return {
    triggers: [...triggers].sort(),
    runner_pools: [...runnerPools].sort(),
    max_permissions: { contents: "read" },
    jobs,
    local_dependencies: localDependencies,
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
    const checkDocument = await loadChecker();
    const report = await validateRepository({ repository: repoDir, root, checkDocument });
    const isMissingRoot =
      report.files.length === 0 &&
      report.diagnostics.length === 1 &&
      report.diagnostics[0].file === root &&
      report.diagnostics[0].path === "$" &&
      report.diagnostics[0].code === "file_not_found";
    if (isMissingRoot) {
      throw new ValidationSetupError("root_not_found", `${root} does not exist in the repository`);
    }
    let rootBytes = Buffer.alloc(0);
    if (report.files.some((f) => f.file === root)) {
      rootBytes = await readFile(join(repoDir, ...root.split("/")));
    }
    const preview = extractRootPreview(root, rootBytes, report);
    return { code: report.status === "valid" ? 0 : 1, report: { ...report, preview } };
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
