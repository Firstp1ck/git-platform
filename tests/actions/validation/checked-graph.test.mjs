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

const CALLEE = ".github/workflows/callee.yml";
const callee = "on:\n  workflow_call:\n    inputs:\n      Flag:\n        type: boolean\n        required: true\n      count:\n        type: number\n        required: false\n      label:\n        type: string\n        default: x\njobs:\n  w:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo\n";
const caller = (jobs) => `on: push\njobs:\n${jobs}`;
const call = (id, withBody, extra = "") => `  ${id}:\n${extra}    uses: ./${CALLEE}\n${withBody === undefined ? "" : `    with:\n${withBody}`}`;

test("null and omitted values cannot satisfy boolean or number inputs on a repeated call", async () => {
  const r = await validate({
    [ROOT]: caller(call("ok", "      flag: false\n      count: 0\n") +
      call("blank", "      flag:\n      count:\n") + call("nil", "      flag: ~\n      count: null\n")),
    [CALLEE]: callee,
  });
  assert.equal(r.status, "invalid");
  assert.deepEqual(r.diagnostics.map((d) => [d.path, d.code]), [
    ["jobs.blank.with.flag", "input_type"], ["jobs.blank.with.count", "input_type"],
    ["jobs.nil.with.flag", "input_type"], ["jobs.nil.with.count", "input_type"],
  ]);
});

test("local calls that supply declared inputs are valid, matching names case-insensitively", async () => {
  const r = await validate({
    [ROOT]: caller(call("a", "      flag: false\n      COUNT: 3\n      label: ${{ github.ref }}\n") + call("b", "      Flag: ${{ github.event_name == 'push' }}\n      count: ${{ 1 }}\n")),
    [CALLEE]: callee,
  });
  assert.deepEqual(brief(r), []);
  assert.equal(r.status, "valid");
});

test("a missing required input is invalid at the caller's uses, an undeclared one at its key", async () => {
  const r = await validate({
    [ROOT]: caller(call("a", "      count: 1\n      extra: x\n") + call("b")),
    [CALLEE]: callee,
  });
  assert.equal(r.status, "invalid");
  assert.deepEqual(brief(r), [
    `invalid:input_required@${ROOT}:4:jobs.a.uses`,
    `invalid:input_unknown@${ROOT}:7:jobs.a.with.extra`,
    `invalid:input_required@${ROOT}:9:jobs.b.uses`,
  ]);
  assert.deepEqual(r.diagnostics.map((d) => [d.column, d.key, d.capability]), [
    [11, "uses", "workflows.call-inputs"],
    [7, "extra", "workflows.call-inputs"],
    [11, "uses", "workflows.call-inputs"],
  ]);
  assert.match(r.diagnostics[0].reason, /Flag/);
});

test("unambiguous literal type mismatches are invalid; expressions and strings for string inputs pass", async () => {
  const r = await validate({
    [ROOT]: caller(call("a", "      flag: 'true'\n      count: true\n      label: 7\n") + call("b", "      flag: 1\n      count: '3'\n")),
    [CALLEE]: callee,
  });
  assert.deepEqual(brief(r), [
    `invalid:input_type@${ROOT}:6:jobs.a.with.flag`,
    `invalid:input_type@${ROOT}:7:jobs.a.with.count`,
    `invalid:input_type@${ROOT}:12:jobs.b.with.flag`,
    `invalid:input_type@${ROOT}:13:jobs.b.with.count`,
  ]);
});

test("every call edge is checked, including skipped, repeated and nested callers, without extra reads", async () => {
  const calls = [];
  const mid = ".github/workflows/mid.yml";
  const r = await validate({
    [ROOT]: caller(call("skipped", "      nope: 1\n", "    if: false\n") + call("ok", "      flag: true\n") + `  m:\n    uses: ./${mid}\n`),
    [mid]: `on: workflow_call\njobs:\n${call("inner", "      count: 2\n")}${call("again", "      flag: true\n")}`,
    [CALLEE]: callee,
  }, calls);
  assert.deepEqual(brief(r), [
    `invalid:input_required@${ROOT}:5:jobs.skipped.uses`,
    `invalid:input_unknown@${ROOT}:7:jobs.skipped.with.nope`,
    `invalid:input_required@${mid}:4:jobs.inner.uses`,
  ]);
  assert.deepEqual(calls.sort(), [`workflow:${CALLEE}`, `workflow:${ROOT}`, `workflow:${mid}`]);
  assert.deepEqual(r.files.map((f) => f.file), [CALLEE, ROOT, mid]);
});

test("a callee without declared inputs refuses every supplied name; reasons carry no values", async () => {
  const secret = "SENTINEL-INPUT-4471";
  const r = await validate({
    [ROOT]: caller(call("a", `      flag: ${secret}\n      label: "${secret}"\n`)),
    [CALLEE]: "on: [workflow_call]\njobs:\n  w:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo\n",
  });
  assert.deepEqual(brief(r), [`invalid:input_unknown@${ROOT}:6:jobs.a.with.flag`, `invalid:input_unknown@${ROOT}:7:jobs.a.with.label`]);
  assert.doesNotMatch(JSON.stringify(r), new RegExp(secret));
  assert.deepEqual(Object.keys(r), ["version", "status", "executable", "files", "pins", "diagnostics"]);
});

const SECRET_CALLEE = ".github/workflows/secrets.yml";
const secretCallee = "on:\n  workflow_call:\n    secrets:\n      Deploy_Key:\n        required: true\n      optional:\n        required: false\njobs:\n  w:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo\n";
const secretCall = (id, body) => `  ${id}:\n    uses: ./${SECRET_CALLEE}\n${body}`;

test("passed secrets follow the callee's declarations; inherit is not checked", async () => {
  const ok = await validate({
    [ROOT]: caller(secretCall("a", "    secrets:\n      deploy_key: ${{ secrets.KEY }}\n") + secretCall("b", "    secrets: inherit\n")),
    [SECRET_CALLEE]: secretCallee,
  });
  assert.deepEqual(brief(ok), []);
  const bad = await validate({
    [ROOT]: caller(secretCall("a", "    secrets:\n      optional: ${{ secrets.X }}\n      extra: ${{ secrets.X }}\n") + secretCall("b", "")),
    [SECRET_CALLEE]: secretCallee,
  });
  assert.deepEqual(brief(bad), [
    `invalid:secret_required@${ROOT}:4:jobs.a.uses`,
    `invalid:secret_unknown@${ROOT}:7:jobs.a.secrets.extra`,
    `invalid:secret_required@${ROOT}:9:jobs.b.uses`,
  ]);
  assert.deepEqual(bad.diagnostics.map((d) => d.capability), Array(3).fill("workflows.call-secrets"));
  assert.match(bad.diagnostics[0].reason, /Deploy_Key/);
  const undeclared = await validate({
    [ROOT]: caller(secretCall("a", "    secrets:\n      any: ${{ secrets.X }}\n")),
    [SECRET_CALLEE]: "on: workflow_call\njobs:\n  w:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo\n",
  });
  assert.deepEqual(brief(undeclared), [`invalid:secret_unknown@${ROOT}:6:jobs.a.secrets.any`]);
});
