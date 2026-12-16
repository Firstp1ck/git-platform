// Tests for the offline document checker. They read only frozen fixtures in
// this repository, exercise the real pinned parser, and start no process.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { checkDocument } from "./document.mjs";
import { LIMITS } from "./yaml.mjs";

const here = new URL(".", import.meta.url);
const read = (rel) => readFileSync(new URL(rel, here));
const W = ".github/workflows/ci.yml";
const check = (text, kind = "workflow", file = W) => checkDocument(file, Buffer.from(text, "utf8"), kind);
const brief = (r) => r.diagnostics.map((d) => `${d.kind}:${d.code}@${d.line}:${d.path}`);
const workflow = (body) => `name: t\non: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n${body}`;

// Cases whose expected diagnostic depends on repository paths, destinations
// or reviewed pins. The repository checker owns those; this checker must
// report the reference and stay silent.
const REPOSITORY_OWNED = new Set(["invalid-local-workflow-cycle", "invalid-missing-local-action", "unsupported-unreviewed-remote-action"]);

const kindOf = (file) => (/(^|\/)action\.ya?ml$/.test(file) ? "action" : "workflow");

function assertShape(r) {
  assert.equal(typeof r.callable, "boolean");
  for (const d of r.diagnostics) {
    for (const f of ["file", "path", "key", "kind", "code", "reason", "capability"]) {
      assert.equal(typeof d[f], "string", f);
      assert.ok(d[f].length > 0, f);
    }
    assert.ok(Number.isInteger(d.line) && d.line >= 1);
    assert.ok(Number.isInteger(d.column) && d.column >= 1);
    assert.ok(["invalid", "unsupported"].includes(d.kind));
    assert.doesNotMatch(d.reason, /\/(home|mnt|tmp|usr)\//);
  }
  for (const ref of r.references) {
    assert.ok(["workflow", "action"].includes(ref.kind));
    assert.match(ref.path, /\.uses$/);
    assert.ok(ref.line >= 1 && ref.column >= 1);
  }
}

test("frozen cases match the document profile", async (t) => {
  const { cases } = JSON.parse(read("cases.json"));
  assert.equal(cases.length, 20);
  for (const c of cases) {
    await t.test(c.id, async () => {
      const diags = [];
      const refs = [];
      for (const [file, text] of Object.entries(c.files)) {
        const r = await check(text, kindOf(file), file);
        assertShape(r);
        diags.push(...r.diagnostics);
        refs.push(...r.references);
      }
      if (c.status === "valid" || REPOSITORY_OWNED.has(c.id)) {
        assert.deepEqual(diags, [], JSON.stringify(diags));
        for (const e of c.expect) {
          assert.ok(refs.some((ref) => ref.file === e.file && ref.line === e.line), `reference at ${e.file}:${e.line}`);
        }
        return;
      }
      assert.ok(diags.length > 0);
      if (c.status === "invalid") assert.ok(diags.some((d) => d.kind === "invalid"));
      else assert.ok(diags.every((d) => d.kind === "unsupported"), JSON.stringify(diags));
      for (const d of diags) {
        assert.ok(c.expect.some((e) => e.file === d.file && (e.line === undefined || e.line === d.line) && (e.key === undefined || e.key === d.key)),
          `unexpected ${JSON.stringify(d)}`);
      }
      for (const e of c.expect) assert.ok(diags.some((d) => d.file === e.file && (e.line === undefined || d.line === e.line)), `missing ${JSON.stringify(e)}`);
    });
  }
});

const M0 = {
  "shared-matrix": [".github/workflows/shared-matrix.yml"],
  "cache-probe": [".github/workflows/cache-probe.yml"],
  lifecycle: [".github/workflows/lifecycle.yml", ".github/actions/post-recorder/action.yml"],
  "checkout-composite": [".github/workflows/checkout-composite.yml", ".github/actions/digest-file/action.yml"],
};

test("M0 positive fixtures match the profile with all references", async () => {
  const refs = [];
  for (const [repo, files] of Object.entries(M0)) {
    for (const file of files) {
      const r = await checkDocument(file, read(`../spike/repos/${repo}/${file}`), kindOf(file));
      assertShape(r);
      assert.deepEqual(r.diagnostics, [], `${repo}/${file}: ${brief(r)}`);
      assert.equal(r.callable, false);
      refs.push(...r.references.map((x) => `${x.kind} ${x.ref} ${x.path}:${x.line}`));
    }
  }
  assert.deepEqual(refs, [
    "action actions/upload-artifact@v4 jobs.produce-artifacts.steps[1].uses:33",
    "action actions/download-artifact@v5 jobs.consume-artifacts.steps[0].uses:49",
    "action actions/cache@0057852bfaa89a56745cba8c7296529d2fc39830 jobs.probe.steps[0].uses:16",
    "action actions/checkout@11d5960a326750d5838078e36cf38b85af677262 jobs.lifecycle.steps[0].uses:10",
    "action ./.github/actions/post-recorder jobs.lifecycle.steps[1].uses:15",
    "action actions/checkout@11d5960a326750d5838078e36cf38b85af677262 jobs.composite.steps[0].uses:10",
    "action ./.github/actions/digest-file jobs.composite.steps[1].uses:16",
  ]);
});

const negative = (name) => read(`../spike/repos/negative/.github/workflows/${name}`);
// `concurrency@8` left this list when M5 added concurrency groups; the fixture bytes stay frozen.
const IGNORED = ["permissions@5", "jobs.bounded.timeout-minutes@15", "jobs.bounded.environment@16"];
const pathsAt = (r) => r.diagnostics.map((d) => `${d.path}@${d.line}`);

test("combined ignored keys are each refused at their line", async () => {
  const r = await checkDocument(".github/workflows/ignored-keys.yml", negative("ignored-keys.yml"), "workflow");
  assert.deepEqual(pathsAt(r), IGNORED);
  assert.ok(r.diagnostics.every((d) => d.kind === "unsupported"));
  assert.deepEqual(r.diagnostics.map((d) => d.key), ["permissions", "timeout-minutes", "environment"]);
});

test("combined ignored keys survive unrelated invalid input", async () => {
  const text = `${negative("ignored-keys.yml").toString("utf8")}      - run: echo \${{ nosuch.value }}\n        retry: 2\n`;
  const r = await check(text, "workflow", ".github/workflows/ignored-keys.yml");
  for (const k of IGNORED) assert.ok(pathsAt(r).includes(k), `${k} in ${pathsAt(r)}`);
  assert.ok(r.diagnostics.some((d) => d.kind === "invalid" && d.code === "expression-context" && d.line === 20));
  assert.ok(r.diagnostics.some((d) => d.kind === "invalid" && d.code === "unknown-key" && d.key === "retry"));
});

test("single-key refusals from revision 2", async () => {
  const { cases } = JSON.parse(read("../spike/negative/refusals-r3.json"));
  for (const c of cases.filter((x) => x.inline_workflow)) {
    const r = await check(c.inline_workflow, "workflow", ".github/workflows/ignored-keys.yml");
    const expected = c.key.split(".").pop() === "concurrency" ? [] : [`${c.key}@${c.line}`];
    assert.deepEqual(pathsAt(r), expected, c.id);
  }
});

test("revision 1 refusals stay located", async () => {
  let r = await checkDocument(".github/workflows/x.yml", negative("unsupported-on-skipped-branch.yml"), "workflow");
  assert.deepEqual(pathsAt(r), ["jobs.never.services@14"]);
  r = await checkDocument(".github/workflows/x.yml", negative("unmapped-label.yml"), "workflow");
  assert.deepEqual(pathsAt(r), ["jobs.windows.runs-on@7"]);
  r = await checkDocument(".github/workflows/x.yml", negative("unpinned-remote-action.yml"), "workflow");
  assert.deepEqual(r.diagnostics, []);
  assert.deepEqual(r.references, [{ kind: "action", ref: "actions/setup-node@v4", file: ".github/workflows/x.yml", path: "jobs.remote.steps[0].uses", line: 9, column: 15 }]);
});

test("document byte limit is exact", async () => {
  const head = workflow("    steps:\n      - run: echo\n");
  const pad = (n) => `${head}#${"x".repeat(n - head.length - 2)}\n`;
  assert.equal(Buffer.byteLength(pad(LIMITS.bytes)), LIMITS.bytes);
  assert.deepEqual(brief(await check(pad(LIMITS.bytes))), []);
  assert.deepEqual(brief(await check(pad(LIMITS.bytes + 1))), ["invalid:file-too-large@1:$"]);
});

test("encoding guards locate the bad byte", async () => {
  const bad = Buffer.concat([Buffer.from("name: t\non: push\njobs:\n  a: "), Buffer.from([0xc3, 0x28]), Buffer.from("\n")]);
  let r = await checkDocument(W, bad, "workflow");
  assert.deepEqual(brief(r), ["invalid:invalid-utf8@4:$"]);
  assert.equal(r.diagnostics[0].column, 6);
  r = await checkDocument(W, Buffer.from("name: t\non: push\x00\n"), "workflow");
  assert.deepEqual(brief(r), ["invalid:nul-byte@2:$"]);
  assert.deepEqual(brief(await check("")), ["invalid:empty-document@1:$"]);
  assert.deepEqual(brief(await check("# only a comment\n")), ["invalid:empty-document@1:$"]);
});

test("one YAML 1.2 document only", async () => {
  assert.deepEqual(brief(await check(`${workflow("    steps:\n      - run: echo\n")}---\nname: two\n`)), ["invalid:multiple-documents@8:$"]);
  assert.deepEqual(brief(await check(`%YAML 1.1\n---\n${workflow("    steps:\n      - run: echo\n")}`)), ["invalid:yaml-version@1:$"]);
});

test("keys must be unique non-empty strings", async () => {
  assert.deepEqual(brief(await check(workflow("    env:\n      1: one\n    steps:\n      - run: echo\n"))), ["invalid:non-string-key@7:jobs.a.env.\"<non-string key>\""]);
  assert.deepEqual(brief(await check(workflow("    env:\n      true: yes\n    steps:\n      - run: echo\n"))).map((s) => s.split("@")[0]), ["invalid:non-string-key"]);
  assert.deepEqual(brief(await check(workflow("    env:\n      ~: x\n    steps:\n      - run: echo\n"))).map((s) => s.split("@")[0]), ["invalid:non-string-key"]);
  assert.deepEqual(brief(await check(workflow("    env:\n      \"\": x\n    steps:\n      - run: echo\n"))), ["invalid:empty-key@7:jobs.a.env.\"\""]);
  assert.deepEqual(brief(await check(workflow("    env: &e {A: 1}\n    steps:\n      - run: echo\n      - env:\n          *e : x\n        run: echo\n"))).map((s) => s.split("@")[0]), ["invalid:non-string-key"]);
  assert.deepEqual(brief(await check(workflow("    env: &e {A: 1}\n    steps:\n      - run: echo\n        with:\n          ? [*e, *e]\n          : x\n"))).map((s) => s.split("@")[0]), ["invalid:non-string-key"]);
  const dup = await check(workflow("    steps:\n      - run: echo\n    STEPS:\n      - run: echo\n"));
  assert.deepEqual(brief(dup), ["invalid:duplicate-key@8:jobs.a.STEPS"]);
  assert.equal(dup.diagnostics[0].key, "STEPS");
  const merge = await check(workflow("    env: &e {A: 1}\n    steps:\n      - run: echo\n        env:\n          <<: *e\n"));
  assert.deepEqual(brief(merge), ["invalid:merge-key@10:jobs.a.steps[0].env.\"<<\""]);
});

test("tags are rejected before conversion", async () => {
  assert.deepEqual(brief(await check(workflow("    steps:\n      - run: !!str echo\n"))), ["unsupported:yaml-core-tag@7:jobs.a.steps[0].run"]);
  assert.deepEqual(brief(await check(workflow("    steps:\n      - run: !custom echo\n"))), ["invalid:yaml-tag@7:jobs.a.steps[0].run"]);
});

test("aliases are bounded and resolved before conversion", async () => {
  assert.deepEqual(brief(await check(workflow("    env: *later\n    steps:\n      - run: echo\n  b:\n    runs-on: ubuntu-latest\n    env: &later {A: 1}\n    steps:\n      - run: echo\n"))),
    ["invalid:undefined-alias@6:jobs.a.env"]);
  const list = (n) => Array.from({ length: n }, (_, i) => `    a${i}: *v\n`).join("");
  const aliasDoc = (n) => `name: t\non: push\nenv:\n  BASE: &v x\njobs:\n  a:\n    runs-on: ubuntu-latest\n    env:\n${list(n).replace(/^ {4}/gm, "      ")}    steps:\n      - run: echo\n`;
  assert.deepEqual(brief(await check(aliasDoc(LIMITS.aliases))), []);
  assert.deepEqual(brief(await check(aliasDoc(LIMITS.aliases + 1))).map((s) => s.split("@")[0]), ["invalid:alias-limit"]);

  const items = Array.from({ length: 160 }, (_, i) => `v${i}`).join(", ");
  const bomb = (n) => `name: t\non: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n    strategy:\n      matrix:\n        base: &l [${items}]\n${Array.from({ length: n }, (_, i) => `        d${i}: *l\n`).join("")}    steps:\n      - run: echo\n`;
  assert.deepEqual(brief(await check(bomb(100))).filter((s) => s.startsWith("invalid")), []);
  assert.deepEqual(brief(await check(bomb(128))), ["invalid:expanded-node-limit@1:$"]);

  const big = "y".repeat(20_000);
  const chars = (n) => `name: t\non: push\nenv:\n  S: &s ${big}\njobs:\n  a:\n    runs-on: ubuntu-latest\n    env:\n${Array.from({ length: n }, (_, i) => `      E${i}: *s\n`).join("")}    steps:\n      - run: echo\n`;
  assert.deepEqual(brief(await check(chars(100))), []);
  assert.deepEqual(brief(await check(chars(105))), ["invalid:expanded-scalar-limit@1:$"]);
});

test("nesting and source node limits are exact", async () => {
  const nest = (n) => `name: t\non: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo\n        with:\n          x: ${"[".repeat(n - 6)}1${"]".repeat(n - 6)}\n`;
  assert.deepEqual(brief(await check(nest(LIMITS.depth))).filter((s) => s.includes("limit")), []);
  assert.deepEqual(brief(await check(nest(LIMITS.depth + 1))).map((s) => s.split("@")[0]), ["invalid:depth-limit"]);
  const seq = (n) => `x:\n${"  - 1\n".repeat(n)}`;
  assert.ok(!brief(await check(seq(LIMITS.sourceNodes - 3))).some((s) => s.includes("source-node-limit")));
  assert.deepEqual(brief(await check(seq(LIMITS.sourceNodes - 2))).map((s) => s.split("@")[0]), ["invalid:source-node-limit"]);
});

test("expression grammar and contexts follow the pinned parser", async () => {
  assert.deepEqual(brief(await check(workflow("    steps:\n      - run: echo ${{ nosuch.value }}\n"))), ["invalid:expression-context@7:jobs.a.steps[0].run"]);
  assert.deepEqual(brief(await check(workflow("    steps:\n      - run: echo ${{ nofn(1) }}\n"))), ["invalid:expression-function@7:jobs.a.steps[0].run"]);
  assert.deepEqual(brief(await check(workflow("    if: matrix.x == 1\n    steps:\n      - run: echo\n"))), ["invalid:expression-context@6:jobs.a.if"]);
  // A bare condition is only checked during conversion.
  assert.deepEqual(brief(await check(workflow("    if: github.ref == 'x' &&\n    steps:\n      - run: echo\n"))), ["invalid:expression-syntax@6:jobs.a.if"]);
  assert.deepEqual(brief(await check(workflow("    steps:\n      - run: echo\n        if: always( && success()\n"))), ["invalid:expression-syntax@8:jobs.a.steps[0].if"]);
  assert.deepEqual(brief(await check(workflow("    if: false\n    steps:\n      - run: echo ${{ nosuch }}\n"))), ["invalid:expression-context@8:jobs.a.steps[0].run"]);
  assert.deepEqual(brief(await check("name: t\non: push\nrun-name: ${{ steps.x }}\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo\n")), ["invalid:expression-context@3:run-name"]);
  const action = (runs) => `name: a\ndescription: d\nruns:\n${runs}`;
  assert.deepEqual(brief(await check(action("  using: node24\n  main: m.js\n  post: p.js\n  post-if: always() &&\n"), "action", "a/action.yml")), ["invalid:expression-syntax@7:runs.post-if"]);
  assert.deepEqual(brief(await check(action("  using: node24\n  main: m.js\n  pre: p.js\n  pre-if: nosuch.x\n"), "action", "a/action.yml")), ["invalid:expression-context@7:runs.pre-if"]);
  assert.deepEqual(brief(await check(action("  using: node20\n  main: m.js\n  post: p.js\n  post-if: runner.os == 'Linux'\n"), "action", "a/action.yml")), []);
});

test("insert directives and expression keys are named, matrix expressions pass", async () => {
  assert.deepEqual(brief(await check(workflow("    env:\n      ${{ insert }}: ${{ fromJSON('{}') }}\n    steps:\n      - run: echo\n"))),
    ["unsupported:expression-key@7:jobs.a.env.\"${{ insert }}\""]);
  assert.deepEqual(brief(await check(workflow("    ${{ insert }}: {}\n    steps:\n      - run: echo\n"))), ["invalid:expression-not-allowed@6:jobs.a.\"${{ insert }}\""]);
  assert.deepEqual(brief(await check(workflow("    strategy:\n      matrix: ${{ fromJSON('{\"x\":[1]}') }}\n    steps:\n      - run: echo ${{ matrix.x }}\n"))), []);
});

test("job dependencies are checked at needs even without a root job", async () => {
  const jobs = (s) => `name: t\non: push\njobs:\n${s}`;
  const job = (id, needs) => `  ${id}:\n    runs-on: ubuntu-latest\n${needs ? `    needs: ${needs}\n` : ""}    steps:\n      - run: echo\n`;
  assert.deepEqual(brief(await check(jobs(job("b", "[a, zz]") + job("a")))), ["invalid:missing-needs@6:jobs.b.needs[1]"]);
  assert.deepEqual(brief(await check(jobs(job("a", "b") + job("b", "a")))), ["invalid:needs-cycle@6:jobs.a.needs", "invalid:needs-cycle@11:jobs.b.needs"]);
  assert.deepEqual(brief(await check(jobs(job("a", "A")))), ["invalid:missing-needs@6:jobs.a.needs"]);
  assert.deepEqual(brief(await check("name: t\non: push\njobs: {}\n")), ["invalid:no-jobs@3:jobs"]);
});

test("profile separates unsupported features from invalid schema", async () => {
  const r = await check("name: t\non:\n  push:\n    branches: [main]\n  workflow_dispatch:\n    inputs:\n      e:\n        type: environment\n      n:\n        type: number\n      c:\n        type: choice\n        options: [a, b]\npermissions: read-all\ndefaults:\n  run:\n    shell: bash\njobs:\n  a:\n    runs-on: [ubuntu-latest]\n    container: alpine\n    strategy:\n      fail-fast: false\n      matrix:\n        x: [1]\n        include: [{x: 2}]\n    steps:\n      - run: echo\n        shell: pwsh\n      - run: echo\n        retry: 1\n");
  assert.deepEqual(brief(r), [
    "unsupported:event-option@4:on.push.branches",
    "unsupported:input-type@8:on.workflow_dispatch.inputs.e.type",
    "unsupported:workflow-key@14:permissions",
    "unsupported:workflow-key@15:defaults",
    "unsupported:runner-label@20:jobs.a.runs-on",
    "unsupported:job-key@21:jobs.a.container",
    "unsupported:shell@29:jobs.a.steps[0].shell",
    "invalid:unknown-key@31:jobs.a.steps[1].retry",
  ]);
});

test("the job graph profile admits strategy controls, matrix include/exclude and job continue-on-error", async () => {
  const r = await check(workflow("    continue-on-error: ${{ matrix.x == 2 }}\n    strategy:\n      fail-fast: false\n      max-parallel: 2\n      matrix:\n        x: [1, 2]\n        include: [{x: 3}]\n        exclude: [{x: 1}]\n    steps:\n      - run: echo ${{ matrix.x }}\n"));
  assert.deepEqual(brief(r), []);
  assert.deepEqual(brief(await check(workflow("    strategy:\n      bogus: 1\n    steps:\n      - run: echo\n"))).map((s) => s.split("@")[0]), ["invalid:unknown-key"]);
});

test("the profile admits workflow and job concurrency", async () => {
  const text = "name: t\non: push\nconcurrency:\n  group: ci-${{ github.ref }}\n  cancel-in-progress: ${{ github.ref != 'refs/heads/main' }}\njobs:\n  a:\n    runs-on: ubuntu-latest\n    concurrency:\n      group: deploy-${{ matrix.x }}\n      queue: max\n    strategy:\n      matrix:\n        x: [1]\n    steps:\n      - run: echo\n  b:\n    runs-on: ubuntu-latest\n    concurrency: b-group\n    steps:\n      - run: echo\n";
  assert.deepEqual(brief(await check(text)), []);
});

test("events accept scalar, list and mapping forms", async () => {
  const body = "jobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo\n";
  assert.deepEqual(brief(await check(`on: [push, schedule]\n${body}`)), ["unsupported:event@1:on[1]"]);
  assert.deepEqual(brief(await check(`on: pull_request\n${body}`)), ["unsupported:event@1:on"]);
  const call = await check("on:\n  workflow_call:\n    inputs:\n      flag:\n        type: boolean\n        default: false\n    outputs:\n      o:\n        value: ${{ jobs.a.outputs.x }}\n    secrets:\n      token:\n        required: false\njobs:\n  a:\n    runs-on: ubuntu-latest\n    outputs:\n      x: ${{ steps.s.outputs.y }}\n    steps:\n      - id: s\n        run: echo ${{ inputs.flag }}\n");
  assert.deepEqual(brief(call), []);
  assert.deepEqual(call.secrets, [{ name: "token", required: false }]);
  assert.equal(call.callable, true);
  assert.equal((await check(`on: [workflow_call]\n${body}`)).callable, true);
  assert.equal((await check(`on: push\n${body}`)).callable, false);
});

test("call jobs pass secrets as inherit or as exact secrets.NAME mappings", async () => {
  const jobs = (secrets) => `name: t\non: push\njobs:\n  call:\n    uses: ./.github/workflows/r.yml\n${secrets}`;
  const inherit = await check(jobs("    secrets: inherit\n"));
  assert.deepEqual(brief(inherit), []);
  assert.equal(inherit.references[0].secrets, "inherit");
  assert.deepEqual((await check(jobs(""))).references[0].secrets, []);
  const mapped = await check(jobs("    secrets:\n      Target: ${{ secrets.source }}\n      tight: ${{secrets.B_2}}\n"));
  assert.deepEqual(brief(mapped), []);
  assert.deepEqual(mapped.references[0].secrets.map(({ name, source, line, column, path }) => [name, source, line, column, path]), [
    ["Target", "source", 7, 7, "jobs.call.secrets.Target"],
    ["tight", "B_2", 8, 7, "jobs.call.secrets.tight"],
  ]);
  const refused = await check(jobs("    secrets:\n      a: ${{ secrets['x'] }}\n      b: prefix-${{ secrets.x }}\n      c: ${{ secrets.x || secrets.y }}\n      d: ${{ vars.x }}\n      e: 3\n      f: ${{ secrets.github_token }}\n"));
  assert.deepEqual(brief(refused), [
    "unsupported:call-secret-value@7:jobs.call.secrets.a",
    "unsupported:call-secret-value@8:jobs.call.secrets.b",
    "unsupported:call-secret-value@9:jobs.call.secrets.c",
    "unsupported:call-secret-value@10:jobs.call.secrets.d",
    "unsupported:call-secret-value@11:jobs.call.secrets.e",
    "unsupported:call-secret-token@12:jobs.call.secrets.f",
  ]);
  assert.equal(refused.references[0].secrets, undefined);
  // Review round 1 (Sol, at 290b271): names and counts the server refuses are refused here too.
  const names = await check(jobs("    secrets:\n      DEPLOY-KEY: ${{ secrets.TOKEN }}\n      9lives: ${{ secrets.TOKEN }}\n      ok_1: ${{ secrets.TOKEN }}\n"));
  assert.deepEqual(brief(names), ["unsupported:call-secret-name@7:jobs.call.secrets.DEPLOY-KEY", "unsupported:call-secret-name@8:jobs.call.secrets.9lives"]);
  const many = (n) => jobs(`    secrets:\n${Array.from({ length: n }, (_, i) => `      S${i}: \${{ secrets.TOKEN }}\n`).join("")}`);
  const atLimit = await check(many(200));
  assert.deepEqual(brief(atLimit), []);
  assert.equal(atLimit.references[0].secrets.length, 200);
  const overLimit = await check(many(201));
  assert.deepEqual(brief(overLimit), ["unsupported:call-secrets-limit@7:jobs.call.secrets"]);
  assert.equal(overLimit.references[0].secrets, undefined);
  assert.deepEqual(brief(await check(workflow("    secrets: inherit\n    steps:\n      - run: echo\n"))).map((s) => s.split("@")[0]), ["invalid:unknown-key"]);
  const declared = await check("on:\n  workflow_call:\n    secrets:\n      A:\n        description: d\n        required: true\n      b:\n      c:\n        bogus: 1\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo\n");
  assert.deepEqual(declared.secrets, [{ name: "A", required: true }, { name: "b", required: false }, { name: "c", required: false }]);
  assert.deepEqual(brief(declared).map((s) => s.split("@")[0]), ["invalid:unknown-key"]);
});

test("references cover jobs, steps and composite steps", async () => {
  const r = await check("name: t\non: push\njobs:\n  call:\n    uses: org/repo/.github/workflows/w.yml@v1\n    with:\n      x: 1\n  skipped:\n    if: false\n    runs-on: ubuntu-latest\n    steps:\n      - uses: ./local\n      - uses: docker://alpine:3\n");
  assert.deepEqual(r.references.map((x) => `${x.kind}:${x.ref}:${x.path}:${x.line}:${x.column}`), [
    "workflow:org/repo/.github/workflows/w.yml@v1:jobs.call.uses:5:11",
    "action:./local:jobs.skipped.steps[0].uses:12:15",
    "action:docker://alpine:3:jobs.skipped.steps[1].uses:13:15",
  ]);
  assert.deepEqual(r.diagnostics, []);
  const a = await check("name: a\ndescription: d\nruns:\n  using: composite\n  steps:\n    - uses: actions/checkout@v4\n    - uses: ./inner\n    - run: echo\n      shell: bash\n      timeout-minutes: 1\n", "action", "x/action.yml");
  assert.deepEqual(a.references.map((x) => `${x.kind}:${x.ref}:${x.path}`), ["action:actions/checkout@v4:runs.steps[0].uses", "action:./inner:runs.steps[1].uses"]);
  assert.deepEqual(brief(a), ["invalid:unknown-key@10:runs.steps[2].timeout-minutes"]);
});

test("action metadata profile", async () => {
  const action = (runs) => `name: a\ndescription: d\nruns:\n${runs}`;
  assert.deepEqual(brief(await check(action("  using: node16\n  main: m.js\n"), "action", "a/action.yml")), ["unsupported:runtime@4:runs.using"]);
  assert.deepEqual(brief(await check(action("  using: docker\n  image: Dockerfile\n"), "action", "a/action.yml")), ["unsupported:runtime@4:runs.using"]);
  assert.deepEqual(brief(await check(action("  using: composite\n  steps:\n    - run: echo\n"), "action", "a/action.yml")), ["invalid:missing-key@6:runs.steps[0]"]);
  assert.deepEqual(brief(await check(action("  using: composite\n  steps:\n    - run: echo\n      shell: python\n"), "action", "a/action.yml")), ["unsupported:shell@7:runs.steps[0].shell"]);
});

test("multiple errors accumulate in deterministic order", async () => {
  const text = "name: t\non: push\nconcurrency: x\njobs:\n  a:\n    runs-on: macos-latest\n    services:\n      db:\n        image: postgres\n    retry: 1\n    steps:\n      - run: echo ${{ nosuch.x }}\n      - run: echo ${{ 1 + }}\n";
  const one = await check(text);
  const two = await check(text);
  assert.deepEqual(one, two);
  assert.deepEqual(brief(one), [
    "unsupported:runner-label@6:jobs.a.runs-on",
    "unsupported:job-key@7:jobs.a.services",
    "invalid:unknown-key@10:jobs.a.retry",
    "invalid:expression-context@12:jobs.a.steps[0].run",
    "invalid:expression-syntax@13:jobs.a.steps[1].run",
  ]);
});

test("diagnostics are capped and never echo values or host paths", async () => {
  const many = Array.from({ length: 300 }, (_, i) => `      k${i}: \${{ nosuch${i}.x }}\n`).join("");
  const r = await check(workflow(`    steps:\n      - run: echo\n        with:\n${many}`));
  assert.equal(r.diagnostics.length, 100);
  assert.equal(r.diagnostics.at(-1).code, "diagnostic-limit");
  const secret = "SENTINEL-VALUE-7731";
  const s = await check(workflow(`    steps:\n      - run: echo \${{ '${secret}' && }}\n      - run: [${secret}\n`));
  assert.ok(s.diagnostics.length > 0);
  assert.doesNotMatch(JSON.stringify(s.diagnostics), new RegExp(secret));
  const y = await check(`name: ${secret}\non: [push\n`);
  assert.doesNotMatch(JSON.stringify(y.diagnostics), new RegExp(secret));
});

test("contract misuse fails loudly", async () => {
  await assert.rejects(checkDocument(W, Buffer.from("x: 1\n"), "composite"), TypeError);
  await assert.rejects(checkDocument("", Buffer.from("x: 1\n"), "workflow"), TypeError);
  await assert.rejects(checkDocument(W, "x: 1\n", "workflow"), TypeError);
});

test("non-string or blank uses is invalid at its value and never becomes a reference", async () => {
  const step = (v) => workflow(`    steps:\n      - uses: ${v}\n`);
  for (const v of ["false", "123", "''", "'  '"]) {
    const r = await check(step(v));
    assert.deepEqual(r.references, [], v);
    assert.deepEqual(brief(r).map((s) => s.replace(/^invalid:(invalid-type|invalid-value)@/, "invalid@")), ["invalid@7:jobs.a.steps[0].uses"], v);
  }
  for (const v of ["false", "123", "''", "' '"]) {
    const r = await check(`name: t\non: push\njobs:\n  call:\n    uses: ${v}\n`);
    assert.deepEqual(r.references, [], v);
    assert.deepEqual(brief(r).map((s) => s.replace(/^invalid:(invalid-type|invalid-value)@/, "invalid@")), ["invalid@5:jobs.call.uses"], v);
  }
  const action = (v) => `name: a\ndescription: d\nruns:\n  using: composite\n  steps:\n    - uses: ${v}\n`;
  for (const v of ["false", "123", "''", "' '"]) {
    const r = await check(action(v), "action", "a/action.yml");
    assert.deepEqual(r.references, [], v);
    assert.deepEqual(brief(r).map((s) => s.replace(/^invalid:(invalid-type|invalid-value)@/, "invalid@")), ["invalid@6:runs.steps[0].uses"], v);
  }
});

test("non-string needs entries stay visible at their location", async () => {
  const jobs = (needs) => `name: t\non: push\njobs:\n  b:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo\n  a:\n    runs-on: ubuntu-latest\n    needs: ${needs}\n    steps:\n      - run: echo\n`;
  assert.deepEqual(brief(await check(jobs("false"))), ["invalid:invalid-type@10:jobs.a.needs"]);
  assert.deepEqual(brief(await check(jobs("123"))), ["invalid:invalid-type@10:jobs.a.needs"]);
  assert.deepEqual(brief(await check(jobs("[b, false, 123]"))), ["invalid:invalid-type@10:jobs.a.needs[1]", "invalid:invalid-type@10:jobs.a.needs[2]"]);
  assert.deepEqual(brief(await check(jobs("[b]"))), []);
  // A typed false stays valid where the schema allows it.
  assert.deepEqual(brief(await check(workflow("    if: false\n    steps:\n      - run: echo\n        if: false\n        continue-on-error: false\n"))), []);
});

test("aliased uses and needs are located at the alias, not the anchor", async () => {
  const r = await check("name: t\non: push\nenv:\n  R: &r ./.github/workflows/b.yml\n  N: &n zz\n  S: &s ./local\njobs:\n  call:\n    uses: *r\n  a:\n    runs-on: ubuntu-latest\n    needs: *n\n    steps:\n      - uses: *s\n");
  assert.deepEqual(r.references.map((x) => `${x.ref}@${x.line}:${x.column}:${x.path}`), [
    "./.github/workflows/b.yml@9:11:jobs.call.uses",
    "./local@14:15:jobs.a.steps[0].uses",
  ]);
  assert.deepEqual(brief(r), ["invalid:missing-needs@12:jobs.a.needs"]);
  const list = await check("name: t\non: push\nenv:\n  N: &n zz\njobs:\n  a:\n    runs-on: ubuntu-latest\n    needs: [*n]\n    steps:\n      - run: echo\n");
  assert.deepEqual(brief(list), ["invalid:missing-needs@8:jobs.a.needs[0]"]);
  assert.equal(list.diagnostics[0].column, 13);
});

test("a workflow needs at least one event and runnable jobs need steps", async () => {
  const body = "jobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo\n";
  assert.deepEqual(brief(await check(`on: {}\n${body}`)), ["invalid:no-events@1:on"]);
  assert.deepEqual(brief(await check(`on: []\n${body}`)), ["invalid:no-events@1:on"]);
  assert.deepEqual(brief(await check(`on: [push]\n${body}`)), []);
  assert.deepEqual(brief(await check("on: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n")), ["invalid:missing-key@3:jobs.a"]);
  assert.deepEqual(brief(await check("on: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps: []\n")), ["invalid:no-steps@5:jobs.a.steps"]);
  assert.deepEqual(brief(await check("on: push\njobs:\n  a:\n    if: false\n    runs-on: ubuntu-latest\n    steps: []\n")), ["invalid:no-steps@6:jobs.a.steps"]);
  // A reusable call has no steps of its own.
  assert.deepEqual(brief(await check("on: push\njobs:\n  call:\n    uses: org/repo/.github/workflows/w.yml@v1\n")), []);
  // A non-sequence keeps the parser's existing diagnosis only.
  assert.ok(!brief(await check("on: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps: x\n")).some((s) => s.includes("no-steps") || s.includes("missing-key")));
});

test("run commands must not be blank", async () => {
  assert.deepEqual(brief(await check(workflow("    steps:\n      - run: ''\n"))), ["invalid:empty-run@7:jobs.a.steps[0].run"]);
  assert.deepEqual(brief(await check(workflow("    steps:\n      - run: |\n          \n      - run: echo\n"))), ["invalid:empty-run@7:jobs.a.steps[0].run"]);
  const action = (steps) => `name: a\ndescription: d\nruns:\n  using: composite\n${steps}`;
  assert.deepEqual(brief(await check(action("  steps:\n    - run: '  '\n      shell: bash\n"), "action", "a/action.yml")), ["invalid:empty-run@6:runs.steps[0].run"]);
  assert.deepEqual(brief(await check(action("  steps: []\n"), "action", "a/action.yml")), ["invalid:no-steps@5:runs.steps"]);
  // Missing composite steps already has the parser's diagnosis.
  assert.equal(brief(await check(action(""), "action", "a/action.yml")).length, 1);
});

test("an empty YAML value is not a command in ordinary or composite steps", async () => {
  for (const value of ["", "null", "~"]) {
    const r = await check(workflow(`    steps:\n      - run: ${value}\n`));
    assert.deepEqual(brief(r), ["invalid:empty-run@7:jobs.a.steps[0].run"]);
    const action = `name: local\ndescription: d\nruns:\n  using: composite\n  steps:\n    - run: ${value}\n      shell: bash\n`;
    assert.deepEqual(brief(await check(action, "action", "action.yml")), ["invalid:empty-run@6:runs.steps[0].run"]);
  }
});

test("empty and null scalar references point to each alias site and preserve later columns", async () => {
  for (const value of ["null", "''"]) {
    const src = `on: push\nenv:\n  V: &empty ${value}\njobs:\n  a:\n    runs-on: ubuntu-latest\n    needs: [*empty, absent]\n    steps:\n      - uses: *empty\n`;
    const { diagnostics } = await check(src);
    assert.deepEqual([...new Set(diagnostics.map((d) => `${d.path}@${d.line}:${d.column}`))], [
      "jobs.a.needs[0]@7:13", "jobs.a.needs[1]@7:21", "jobs.a.steps[0].uses@9:15",
    ]);
    assert.ok(diagnostics.every((d) => d.kind === "invalid"));
  }
});

test("call inputs carry names, key locations and literal types but no values", async () => {
  const decl = await check("on:\n  workflow_call:\n    inputs:\n      a:\n        type: boolean\n        required: true\n      b:\n        type: number\n      c:\n        type: string\n        required: false\njobs:\n  w:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo\n");
  assert.deepEqual(decl.inputs, [
    { name: "a", required: true, type: "boolean" },
    { name: "b", required: false, type: "number" },
    { name: "c", required: false, type: "string" },
  ]);
  const r = await check("name: t\non: push\njobs:\n  call:\n    uses: ./.github/workflows/w.yml\n    with:\n      t: true\n      n: 2\n      s: SECRET-VALUE\n      e: ${{ github.ref }}\n      z:\n  bare:\n    uses: ./.github/workflows/w.yml\n");
  assert.deepEqual(r.references.map((x) => x.with), [
    [
      { name: "t", path: "jobs.call.with.t", line: 7, column: 7, type: "boolean" },
      { name: "n", path: "jobs.call.with.n", line: 8, column: 7, type: "number" },
      { name: "s", path: "jobs.call.with.s", line: 9, column: 7, type: "string" },
      { name: "e", path: "jobs.call.with.e", line: 10, column: 7, type: "expression" },
      { name: "z", path: "jobs.call.with.z", line: 11, column: 7, type: "other" },
    ],
    [],
  ]);
  assert.doesNotMatch(JSON.stringify(r.references), /SECRET-VALUE/);
  const dynamic = await check("name: t\non: push\njobs:\n  call:\n    uses: ./.github/workflows/w.yml\n    with:\n      ${{ x }}: 1\n");
  assert.equal(dynamic.references[0].with, undefined);
});

test("aliased profile values are located at the alias, checked by the anchor's value", async () => {
  const at = (r) => r.diagnostics.map((d) => `${d.code}@${d.line}:${d.column}:${d.path}`);
  const r = await check("name: AliasLoc\non: push\nenv:\n  ACT: &a ./.github/actions/absent\n  RUNNER: &r macos-latest\n  SH: &s python\n  JOB: &j missing\njobs:\n  build:\n    runs-on: *r\n    needs: *j\n    steps:\n      - uses: *a\n      - run: echo ok\n        shell: *s\n");
  assert.deepEqual(at(r), ["runner-label@10:14:jobs.build.runs-on", "missing-needs@11:12:jobs.build.needs", "shell@15:16:jobs.build.steps[1].shell"]);
  assert.deepEqual(r.references.map((x) => `${x.line}:${x.path}`), ["13:jobs.build.steps[0].uses"]);
  // Supported values behind an alias stay accepted.
  assert.deepEqual(at(await check("name: t\non: push\nenv:\n  R: &r ubuntu-latest\n  S: &s bash\njobs:\n  a:\n    runs-on: *r\n    steps:\n      - run: echo\n        shell: *s\n")), []);
  assert.deepEqual(at(await check("name: t\nenv:\n  E: &e schedule\non: *e\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo\n")), ["event@4:5:on"]);
  assert.deepEqual(at(await check("name: t\nenv:\n  T: &t environment\non:\n  workflow_dispatch:\n    inputs:\n      a:\n        type: *t\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo\n")),
    ["input-type@8:15:on.workflow_dispatch.inputs.a.type"]);
  const action = await check("name: a\ndescription: d\nauthor: &u docker\nruns:\n  using: *u\n  image: x\n", "action", "a/action.yml");
  assert.deepEqual(at(action), ["runtime@5:10:runs.using"]);
});

test("a mapping without an identifiable form gets one located reason and keeps unsupported keys", async () => {
  const full = (r) => r.diagnostics.map((d) => `${d.kind}:${d.code}@${d.line}:${d.path}:${d.reason}`);
  const job = "invalid:missing-key@5:jobs.never:job needs runs-on and steps, or uses";
  assert.deepEqual(full(await check("name: Bad\non: push\njobs:\n  never:\n    permissions: {}\n    if: false\n")),
    ["unsupported:job-key@5:jobs.never.permissions:job key is outside the local static profile", job]);
  assert.deepEqual(full(await check("name: Bad\non: push\njobs:\n  never: {permissions: {}, if: false}\n")),
    ["invalid:missing-key@4:jobs.never:job needs runs-on and steps, or uses", "unsupported:job-key@4:jobs.never.permissions:job key is outside the local static profile"]);
  assert.deepEqual(full(await check("name: Bad\non: push\njobs:\n  never:\n    if: false\n    name: x\n")), [job]);
  const step = "invalid:missing-key@7:jobs.test.steps[0]:step needs run or uses";
  assert.deepEqual(full(await check(workflow("    steps:\n      - if: false\n        name: x\n").replace("  a:\n", "  test:\n"))), [step]);
  assert.deepEqual(brief(await check(workflow("    steps:\n      - {if: false, name: x}\n"))), ["invalid:missing-key@7:jobs.a.steps[0]"]);
  const action = await check("name: a\ndescription: d\nruns:\n  using: composite\n  steps:\n    - if: false\n      name: x\n", "action", "a/action.yml");
  assert.deepEqual(full(action), ["invalid:missing-key@6:runs.steps[0]:step needs run or uses"]);
  // An ordinary job keeps its missing steps diagnosis.
  assert.deepEqual(brief(await check("on: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n    permissions: {}\n")),
    ["invalid:missing-key@3:jobs.a", "unsupported:job-key@5:jobs.a.permissions"]);
});
