import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

import { MAX_JOB_REPORT_BYTES, MAX_MATRIX_CELLS, expandMatrix, expr, gate } from "./evaluate.mjs";

const script = fileURLToPath(new URL("./evaluate.mjs", import.meta.url));
const ok = { result: "success", outputs: {} };

function run(input) {
  const done = spawnSync(process.execPath, [script], { input, encoding: "utf8" });
  return { code: done.status, body: JSON.parse(done.stdout) };
}

test("matrix product follows key order, then exclude, then include", () => {
  const cells = expandMatrix({
    os: ["linux", "mac"],
    node: [18, 20],
    exclude: [{ os: "mac", node: 18 }],
    include: [{ node: 20, experimental: true }, { os: "windows", node: 20 }],
  });
  assert.deepEqual(cells, [
    { os: "linux", node: 18 },
    { os: "linux", node: 20, experimental: true },
    { os: "mac", node: 20, experimental: true },
    { os: "windows", node: 20 },
  ]);
});

test("include never overwrites an original matrix value and adds unmatched entries standalone", () => {
  const cells = expandMatrix({
    fruit: ["apple", "pear"],
    animal: ["cat"],
    include: [
      { color: "green" },
      { color: "pink", animal: "cat" },
      { fruit: "apple", shape: "circle" },
      { fruit: "banana" },
      { fruit: "banana", animal: "cat" },
    ],
  });
  assert.deepEqual(cells, [
    { fruit: "apple", animal: "cat", color: "pink", shape: "circle" },
    { fruit: "pear", animal: "cat", color: "pink" },
    { fruit: "banana" },
    { fruit: "banana", animal: "cat" },
  ]);
});

test("include-only and exclude matching use expression equality", () => {
  assert.deepEqual(expandMatrix({ include: [{ a: 1 }, { a: 2 }] }), [{ a: 1 }, { a: 2 }]);
  assert.deepEqual(expandMatrix({ v: [1, 2], exclude: [{ v: "1" }] }), [{ v: 2 }]);
  assert.deepEqual(expandMatrix({ v: ["A"], exclude: [{ v: "a" }], include: [{ v: "b" }] }), [{ v: "b" }]);
});

test("matrix bounds are checked before expansion", () => {
  const wide = Array.from({ length: 1000 }, (_, i) => i);
  assert.throws(() => expandMatrix({ a: wide, b: wide, c: wide }), (e) => e.code === "matrix_too_large");
  assert.throws(() => expandMatrix({ a: wide.slice(0, 16), b: wide.slice(0, 17) }), (e) => e.code === "matrix_too_large");
  assert.equal(expandMatrix({ a: wide.slice(0, 16), b: wide.slice(0, 16) }).length, MAX_MATRIX_CELLS);
  assert.throws(() => expandMatrix({ a: [] }), (e) => e.code === "matrix_empty");
  assert.throws(() => expandMatrix({ a: [1], exclude: [{ a: 1 }] }), (e) => e.code === "matrix_empty");
  assert.throws(() => expandMatrix({ a: "x" }), (e) => e.code === "matrix_invalid");
  assert.throws(() => expandMatrix([1]), (e) => e.code === "matrix_invalid");
});

test("dynamic matrix reads needs outputs through fromJSON", () => {
  const out = gate({
    contexts: { github: {}, needs: { define: { result: "success", outputs: { colors: '["red","green"]' } } } },
    jobs: [{ id: "produce", needs: ["define"], strategy: { matrix: { color: "${{ fromJSON(needs.define.outputs.colors) }}" } } }],
  });
  assert.deepEqual(
    out.jobs.produce.cells.map((c) => c.matrix),
    [{ color: "red" }, { color: "green" }],
  );
  assert.equal(out.jobs.produce.fail_fast, true);
  assert.equal(out.jobs.produce.max_parallel, null);
  assert.deepEqual(out.jobs.produce.cells[1].strategy, { "fail-fast": true, "job-index": 1, "job-total": 2, "max-parallel": 2 });
});

test("a whole-matrix expression may produce the mapping", () => {
  const out = gate({
    contexts: { needs: { d: { result: "success", outputs: { m: '{"include":[{"x":1},{"x":2}]}' } } } },
    jobs: [{ id: "j", needs: ["d"], strategy: { matrix: "${{ fromJSON(needs.d.outputs.m) }}" } }],
  });
  assert.deepEqual(out.jobs.j.cells.map((c) => c.matrix), [{ x: 1 }, { x: 2 }]);
});

test("job if uses the implicit success() gate and attributes the skip", () => {
  const out = gate({
    contexts: { github: { ref: "refs/heads/main" }, needs: { a: ok, f: { result: "failure", outputs: {} } } },
    jobs: [
      { id: "plain", needs: ["f"] },
      { id: "ref", needs: ["a"], if_expr: "github.ref == 'refs/heads/dev'" },
      { id: "refAfterFail", needs: ["f"], if_expr: "github.ref == 'refs/heads/main'" },
      { id: "always", needs: ["f"], if_expr: "${{ always() }}" },
      { id: "onFailure", needs: ["f"], if_expr: "failure()" },
      { id: "onSuccess", needs: ["a"], if_expr: "success() && github.ref == 'refs/heads/main'" },
      { id: "falseLiteral", needs: [], if_expr: false },
      { id: "root", needs: [] },
    ],
  });
  const view = Object.fromEntries(Object.entries(out.jobs).map(([k, v]) => [k, v.run || v.skip_reason]));
  assert.deepEqual(view, {
    plain: "needs_not_successful",
    ref: "condition_false",
    refAfterFail: "needs_not_successful",
    always: true,
    onFailure: true,
    onSuccess: true,
    falseLiteral: "condition_false",
    root: true,
  });
});

test("failure() sees failed ancestors behind skipped needs; cancelled() follows the run", () => {
  const request = {
    contexts: { needs: { mid: { result: "skipped", outputs: {} } } },
    needs_map: { top: [], mid: ["top"], leaf: ["mid"] },
    results: { top: "failure", mid: "skipped" },
    jobs: [
      { id: "leaf", needs: ["mid"], if_expr: "failure()" },
      { id: "leaf2", needs: ["mid"], if_expr: "cancelled()" },
    ],
  };
  assert.equal(gate(request).jobs.leaf.run, true);
  assert.equal(gate(request).jobs.leaf2.run, false);
  const cancelled = gate({ ...request, cancelled: true });
  assert.equal(cancelled.jobs.leaf.run, false);
  assert.equal(cancelled.jobs.leaf2.run, true);
});

test("success() needs every ancestor to succeed, not only the direct needs", () => {
  const request = {
    contexts: { needs: { rescue: ok } },
    needs_map: { one: [], rescue: ["one"], three: ["rescue"] },
    results: { one: "failure", rescue: "success" },
    jobs: [
      { id: "three", needs: ["rescue"], if_expr: null },
      // Without a status function the implicit success() still applies; always() opts out.
      { id: "three-implicit", needs: ["rescue"], if_expr: "needs.rescue.result == 'success'" },
      { id: "three-ok", needs: ["rescue"], if_expr: "always() && needs.rescue.result == 'success'" },
    ],
  };
  const report = gate(request).jobs;
  assert.deepEqual([report.three.run, report.three.skip_reason], [false, "needs_not_successful"]);
  assert.equal(report["three-implicit"].run, false);
  assert.equal(report["three-ok"].run, true);
  // A skipped ancestor also keeps success() false further down the chain.
  const skipped = gate({ ...request, results: { one: "skipped", rescue: "success" } }).jobs;
  assert.equal(skipped.three.run, false);
  const clean = gate({ ...request, results: { one: "success", rescue: "success" } }).jobs;
  assert.equal(clean.three.run, true);
});

test("strategy fields and per-cell continue-on-error are evaluated", () => {
  const out = gate({
    contexts: { inputs: { parallel: 2 }, vars: { FF: "false" } },
    jobs: [
      {
        id: "j",
        strategy: { matrix: { v: [1, 2, 3] }, fail_fast: "${{ vars.FF == 'true' }}", max_parallel: "${{ inputs.parallel }}" },
        continue_on_error: "${{ matrix.v == 2 || strategy.job-index == 2 }}",
      },
    ],
  });
  assert.equal(out.jobs.j.fail_fast, false);
  assert.equal(out.jobs.j.max_parallel, 2);
  assert.deepEqual(out.jobs.j.cells.map((c) => c.continue_on_error), [false, true, true]);
});

test("errors stay scoped to the failing job", () => {
  const out = gate({
    contexts: {},
    jobs: [
      { id: "bad", if_expr: "github.ref ==" },
      { id: "unknown", if_expr: "secrets.TOKEN" },
      { id: "par", strategy: { max_parallel: 0 } },
      { id: "good" },
    ],
  });
  assert.equal(out.jobs.bad.error.code, "expression_error");
  assert.equal(out.jobs.unknown.error.code, "expression_error");
  assert.equal(out.jobs.par.error.code, "strategy_invalid");
  assert.equal(out.jobs.good.run, true);
});

test("expr mode reports values, strings and errors", () => {
  const out = expr({ cases: [{ expr: "1 == '1'" }, { expr: "NaN" }, { expr: "nope(" }, { expr: "success()", status: { success: true } }] });
  assert.deepEqual(out.results[0], { ok: true, value: true, string: "true", truthy: true });
  assert.equal(out.results[1].string, "NaN");
  assert.equal(out.results[2].ok, false);
  assert.equal(out.results[3].value, true);
});

test("the shared corpus evaluates without crashing the CLI", () => {
  const corpus = JSON.parse(readFileSync(new URL("./expression-corpus.json", import.meta.url), "utf8"));
  const cases = corpus.cases.map((c) => ({ expr: c.expr, contexts: corpus.contexts, status: corpus.status }));
  const { code, body } = run(JSON.stringify({ mode: "expr", cases }));
  assert.equal(code, 0);
  assert.equal(body.results.length, corpus.cases.length);
});

test("CLI rejects malformed requests with exit 2", () => {
  assert.deepEqual(run("not json"), { code: 2, body: { error: { code: "request_invalid", reason: "request is not valid JSON" } } });
  assert.equal(run('{"mode":"other"}').code, 2);
});

test("concurrency groups evaluate per cell and for the workflow", () => {
  const report = gate({
    mode: "gate",
    jobs: [
      {
        id: "deploy",
        needs: [],
        strategy: { matrix: { env: ["a", "b"] } },
        concurrency: { group: "deploy-${{ matrix.env }}-${{ github.ref }}", cancel_in_progress: "${{ matrix.env == 'a' }}", queue: "single" },
      },
      { id: "bad", needs: [], concurrency: { group: "${{ '' }}" } },
      { id: "clash", needs: [], concurrency: { group: "x", cancel_in_progress: true, queue: "max" } },
    ],
    contexts: { github: { ref: "refs/heads/main" }, inputs: { lane: "Fast" } },
    workflow_concurrency: { group: "wf-${{ inputs.lane }}", cancel_in_progress: false, queue: "max" },
    needs_map: { deploy: [], bad: [], clash: [] },
    results: {},
    cancelled: false,
  });
  assert.deepEqual(report.jobs.deploy.cells.map((c) => c.concurrency), [
    { group: "deploy-a-refs/heads/main", cancel_in_progress: true, queue: "single" },
    { group: "deploy-b-refs/heads/main", cancel_in_progress: false, queue: "single" },
  ]);
  assert.equal(report.jobs.bad.error.code, "concurrency_invalid");
  assert.equal(report.jobs.clash.error.code, "concurrency_invalid");
  assert.deepEqual(report.workflow_concurrency, { group: "wf-Fast", cancel_in_progress: false, queue: "max" });
  const long = gate({ mode: "gate", jobs: [], contexts: {}, workflow_concurrency: { group: "x".repeat(401) } });
  assert.equal(long.workflow_concurrency.error.code, "concurrency_invalid");
});

test("call jobs evaluate typed inputs, defaults and empty values", () => {
  const call = {
    id: "build",
    kind: "call",
    needs: ["plan"],
    if_expr: null,
    with: { flag: false, count: "${{ needs.plan.outputs.n }}", label: "v-${{ github.ref_name }}", typed: "${{ inputs.on }}" },
    input_specs: {
      flag: { type: "boolean", required: true, default: null },
      count: { type: "string", required: false, default: null },
      label: { type: "string", required: false, default: null },
      typed: { type: "boolean", required: false, default: null },
      fallback: { type: "number", required: false, default: 7 },
      empty: { type: "boolean", required: false, default: null },
      named: { type: "string", required: false, default: "${{ github.ref_name }}" },
    },
  };
  const contexts = { github: { ref_name: "main" }, inputs: { on: true }, needs: { plan: { result: "success", outputs: { n: "3" } } } };
  const out = gate({ mode: "gate", jobs: [call], contexts, results: { plan: "success" } });
  assert.deepEqual(out.jobs.build, {
    run: true,
    cells: [],
    inputs: { flag: false, count: "3", label: "v-main", typed: true, fallback: 7, empty: false, named: "main" },
  });

  const bad = (with_, specs) =>
    gate({ mode: "gate", jobs: [{ ...call, with: with_, input_specs: specs }], contexts, results: { plan: "success" } }).jobs.build.error.code;
  assert.equal(bad({ flag: "false" }, { flag: { type: "boolean" } }), "call_input_type");
  assert.equal(bad({}, { flag: { type: "boolean", required: true } }), "call_input_missing");
  assert.equal(bad({ other: 1 }, {}), "call_input_unknown");

  const skipped = gate({
    mode: "gate",
    jobs: [call],
    contexts: { ...contexts, needs: { plan: { result: "failure", outputs: {} } } },
    results: { plan: "failure" },
  });
  assert.deepEqual(skipped.jobs.build, { run: false, cells: [], skip_reason: "needs_not_successful" });
});

test("jobs inside a call read local needs and the call's inputs", () => {
  const member = {
    id: "build/test",
    needs: ["build/lint"],
    local_needs: { lint: "build/lint" },
    inputs: { flag: true },
    if_expr: "needs.lint.outputs.ok == 'yes' && inputs.flag",
    strategy: null,
  };
  const contexts = { inputs: { flag: false }, needs: { "build/lint": { result: "success", outputs: { ok: "yes" } } } };
  const out = gate({ mode: "gate", jobs: [member], contexts, results: { "build/lint": "success" } });
  assert.equal(out.jobs["build/test"].run, true);
});

test("call outputs are evaluated from member jobs before dependents", () => {
  const dependent = { id: "deploy", needs: ["build"], if_expr: "needs.build.outputs.version == '1.2'", strategy: null };
  const out = gate({
    mode: "gate",
    jobs: [dependent],
    contexts: { needs: {} },
    results: { build: "success" },
    call_outputs: [
      {
        key: "build",
        result: "success",
        exprs: { version: "${{ jobs.test.outputs.v }}", broken: "${{ fromJSON('x') }}", flag: "${{ inputs.flag }}" },
        jobs: { test: { result: "success", outputs: { v: "1.2" } } },
        inputs: { flag: false },
      },
    ],
  });
  assert.equal(out.jobs.deploy.run, true);
  assert.deepEqual(out.call_outputs.build, { version: "1.2", broken: "", flag: "false" });
});

test("a nested call's outputs feed the outputs of the call around it", () => {
  const out = gate({
    mode: "gate",
    jobs: [{ id: "deploy", needs: ["outer"], if_expr: "needs.outer.outputs.tag == 'v-7'", strategy: null }],
    contexts: { needs: {} },
    results: { outer: "success" },
    call_outputs: [
      {
        key: "outer/inner",
        result: "success",
        exprs: { n: "${{ jobs.leaf.outputs.n }}" },
        jobs: { leaf: { result: "success", outputs: { n: "7" } } },
        inputs: {},
        report: false,
      },
      {
        key: "outer",
        result: "success",
        exprs: { tag: "v-${{ jobs.inner.outputs.n }}", missing: "${{ jobs.gone.outputs.n }}" },
        jobs: { inner: { result: "success", call: "outer/inner" } },
        inputs: {},
      },
    ],
  });
  assert.equal(out.jobs.deploy.run, true);
  assert.deepEqual(out.call_outputs, { outer: { tag: "v-7", missing: "" } });
});

test("call outputs past the bounds fail their dependents instead of growing the report", () => {
  const big = "x".repeat(900 * 1024);
  const repeat = (from) => ({ v: `\${{ format('{0}{0}', ${from}) }}` });
  const out = gate({
    mode: "gate",
    jobs: [
      { id: "after_inner", needs: ["outer"], if_expr: null, strategy: null },
      { id: "after_wide", needs: ["wide"], if_expr: null, strategy: null },
      { id: "fine", needs: ["small"], if_expr: null, strategy: null },
    ],
    contexts: { needs: {} },
    results: { outer: "success", wide: "success", small: "success" },
    call_outputs: [
      {
        key: "outer/inner",
        result: "success",
        exprs: repeat("jobs.leaf.outputs.v"),
        jobs: { leaf: { result: "success", outputs: { v: big } } },
        report: false,
      },
      {
        key: "outer",
        result: "success",
        exprs: { v: "${{ jobs.inner.outputs.v }}" },
        jobs: { inner: { result: "success", call: "outer/inner" } },
      },
      {
        key: "wide",
        result: "success",
        exprs: repeat("jobs.leaf.outputs.v"),
        jobs: { leaf: { result: "success", outputs: { v: "y".repeat(400 * 1024) } } },
      },
      {
        key: "small",
        result: "success",
        exprs: { v: "${{ jobs.leaf.outputs.v }}" },
        jobs: { leaf: { result: "success", outputs: { v: "ok" } } },
      },
    ],
  });
  assert.deepEqual(out.call_outputs_too_large, ["outer/inner", "outer"]);
  assert.equal(out.jobs.after_inner.error.code, "needs_outputs_too_large");
  assert.equal(out.jobs.after_wide.run, true);
  assert.equal(out.call_outputs.wide.v.length, 800 * 1024);
  assert.equal(out.jobs.fine.run, true);
  assert.deepEqual(Object.keys(out.call_outputs).sort(), ["small", "wide"]);
});

test("reported call outputs share one total bound", () => {
  const entries = [0, 1, 2, 3, 4].map((n) => ({
    key: `c${n}`,
    result: "success",
    exprs: { v: "${{ jobs.leaf.outputs.v }}" },
    jobs: { leaf: { result: "success", outputs: { v: String(n).repeat(1000 * 1024) } } },
  }));
  const out = gate({
    mode: "gate",
    jobs: entries.map((e) => ({ id: `after_${e.key}`, needs: [e.key], if_expr: null, strategy: null })),
    contexts: { needs: {} },
    results: Object.fromEntries(entries.map((e) => [e.key, "success"])),
    call_outputs: entries,
  });
  assert.deepEqual(out.call_outputs_too_large, ["c4"]);
  assert.equal(out.jobs.after_c3.run, true);
  assert.equal(out.jobs.after_c4.error.code, "needs_outputs_too_large");
});

test("a job whose cells repeat a large needs value fails instead of overflowing the report", () => {
  const blob = "x".repeat(900 * 1024);
  const needs = { big: { result: "success", outputs: { blob } } };
  const out = gate({
    contexts: { github: {}, needs },
    jobs: [
      { id: "fan", needs: ["big"], strategy: { matrix: { n: [1, 2, 3, 4], blob: ["${{ needs.big.outputs.blob }}"] } } },
      { id: "small", needs: ["big"] },
    ],
  });
  assert.equal(out.jobs.fan.run, false);
  assert.equal(out.jobs.fan.error.code, "graph_too_large");
  assert.match(out.jobs.fan.error.reason, new RegExp(String(MAX_JOB_REPORT_BYTES)));
  assert.equal(out.jobs.small.run, true);
  assert.equal(out.deferred, undefined);
});

test("jobs that fit alone but not together are deferred to a later round", () => {
  const blob = "x".repeat(900 * 1024);
  const needs = { big: { result: "success", outputs: { blob } } };
  const fan = (id) => ({ id, needs: ["big"], strategy: { matrix: { n: [1, 2], blob: ["${{ needs.big.outputs.blob }}"] } } });
  const out = gate({ contexts: { github: {}, needs }, jobs: [fan("one"), fan("two"), { id: "small", needs: ["big"] }] });
  assert.equal(out.jobs.one.cells.length, 2);
  assert.deepEqual(Object.keys(out.jobs).sort(), ["one", "small"]);
  assert.deepEqual(out.deferred, ["two"]);
  const again = gate({ contexts: { github: {}, needs }, jobs: [fan("two")] });
  assert.equal(again.jobs.two.cells.length, 2);
});
