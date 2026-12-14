// Repository graph tests that use the real document checker instead of a
// stand-in, for findings that depend on both modules agreeing on the
// document → graph interface. Repositories are temporary directories; no
// workflow, action or repository code is executed.
import assert from "node:assert/strict";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { after, test } from "node:test";

import { checkDocument } from "./document.mjs";
import { validateRepository } from "./graph.mjs";

const ROOT = ".github/workflows/ci.yml";
const scratch = [];
after(async () => {
  for (const dir of scratch) await rm(dir, { recursive: true, force: true });
});

async function validate(files, calls) {
  const dir = await mkdtemp(join(tmpdir(), "gp-checked-graph-"));
  scratch.push(dir);
  for (const [name, text] of Object.entries(files)) {
    await mkdir(dirname(join(dir, name)), { recursive: true });
    await writeFile(join(dir, name), text);
  }
  const counted = async (file, bytes, kind) => {
    calls?.push(`${kind}:${file}`);
    return checkDocument(file, bytes, kind);
  };
  return validateRepository({ repository: dir, root: ROOT, checkDocument: counted });
}

const brief = (r) => r.diagnostics.map((d) => `${d.kind}:${d.code}@${d.file}:${d.line}:${d.path}`);

test("blank or typed uses is an invalid result, not a checker contract failure", async () => {
  for (const v of ["''", "' '", "false", "123"]) {
    const r = await validate({
      [ROOT]: `on: push\njobs:\n  call:\n    uses: ${v}\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: ${v}\n      - uses: ./.github/actions/c\n`,
      ".github/actions/c/action.yml": `name: c\ndescription: d\nruns:\n  using: composite\n  steps:\n    - uses: ${v}\n`,
    });
    assert.equal(r.status, "invalid", v);
    assert.equal(r.executable, false);
    assert.deepEqual(brief(r).map((s) => s.replace(/^invalid:invalid-(type|value)@/, "invalid@")), [
      "invalid@.github/actions/c/action.yml:6:runs.steps[0].uses",
      `invalid@${ROOT}:4:jobs.call.uses`,
      `invalid@${ROOT}:8:jobs.a.steps[0].uses`,
    ], v);
  }
});
