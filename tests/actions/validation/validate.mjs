// Offline workflow validation command.
//
//   node tests/actions/validation/validate.mjs REPOSITORY .github/workflows/ci.yml
//
// Prints exactly one JSON object on stdout. Exit 0 for a valid result, 1 for
// an invalid or unsupported result and 2 for misuse or setup errors, which
// print { version: 1, executable: false, error: { code, reason } }. Nothing
// is executed, fetched or approved; every report has executable: false.
import { access } from "node:fs/promises";
import { fileURLToPath } from "node:url";

import { ValidationSetupError, checkRootSpelling, resolveRepository, validateRepository } from "./graph.mjs";

const USAGE = "usage: node tests/actions/validation/validate.mjs REPOSITORY .github/workflows/NAME.yml";

/** Load checkDocument from the sibling document.mjs, or throw a setup error. */
export async function loadChecker() {
  const url = new URL("./document.mjs", import.meta.url);
  try {
    await access(fileURLToPath(url));
  } catch {
    throw new ValidationSetupError("checker_missing", "document.mjs is not available next to validate.mjs");
  }
  let mod;
  try {
    mod = await import(url.href);
  } catch {
    throw new ValidationSetupError("checker_load_failed", "document.mjs could not be loaded");
  }
  if (typeof mod.checkDocument !== "function") throw new ValidationSetupError("checker_missing", "document.mjs does not export checkDocument");
  return mod.checkDocument;
}

/**
 * Run the command on `argv` (arguments after the script) and return
 * { code, report } without writing output. `loadChecker` is injectable so the
 * exit mapping can be tested without document.mjs.
 */
export async function main(argv, { loadChecker: load = loadChecker } = {}) {
  try {
    if (argv.length !== 2) throw new ValidationSetupError("usage", USAGE);
    const [repository, root] = argv;
    // Argument checks come before loading the checker so misuse is reported
    // the same way whether or not document.mjs is present.
    checkRootSpelling(root);
    await resolveRepository(repository);
    const checkDocument = await load();
    const report = await validateRepository({ repository, root, checkDocument });
    // The graph reports a missing root as invalid data so library callers see
    // a located diagnostic. On the command line the root is an argument, so a
    // missing root is misuse. A symlinked or nonregular root stays invalid.
    if (isMissingRoot(report, root)) throw new ValidationSetupError("root_not_found", `${root} does not exist in the repository`);
    return { code: report.status === "valid" ? 0 : 1, report };
  } catch (e) {
    const known = e instanceof ValidationSetupError;
    // An unexpected error message can name host paths, so only its code is kept.
    const error = known ? { code: e.code, reason: e.message } : { code: "internal_error", reason: "validation stopped on an unexpected error" };
    return { code: 2, report: { version: 1, executable: false, error } };
  }
}

/** True when the report holds only the graph's file_not_found finding for the root itself. */
function isMissingRoot(report, root) {
  const [only, ...rest] = report.diagnostics;
  return report.files.length === 0 && rest.length === 0 && only?.file === root && only.path === "$" && only.code === "file_not_found";
}

if (import.meta.main) {
  const { code, report } = await main(process.argv.slice(2));
  process.stdout.write(`${JSON.stringify(report)}\n`);
  process.exitCode = code;
}
