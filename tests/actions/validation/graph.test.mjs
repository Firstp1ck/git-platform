// Offline tests for the workflow reference graph and the validate.mjs command.
//
// Every repository here is a real temporary directory. The document checker
// is a small line-based stand-in injected through the public interface, so
// these tests exercise only the graph's destination, boundary and limit
// rules. Parsing and schema behavior belong to document.mjs and its tests.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { mkdir, mkdtemp, readFile, rm, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { after, describe, test } from "node:test";
import { fileURLToPath } from "node:url";

import { LIMITS, ValidationSetupError, validateRepository } from "./graph.mjs";
import { main } from "./validate.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
const CLI = join(HERE, "validate.mjs");
const CASES = JSON.parse(await readFile(join(HERE, "cases.json"), "utf8")).cases;
const ROOT = ".github/workflows/ci.yml";

// Hand-copied from the reviewed fixture pins, not imported, so a changed
// mapping in the graph fails here.
const UPLOAD_V4 = "ea165f8d65b6e75b540449e92b4886f43607fa02";
const DOWNLOAD_V5 = "634f93cb2916e3fdff6788551b99b062d0335ce0";
const CHECKOUT_SHA = "11d5960a326750d5838078e36cf38b85af677262";

const scratch = [];
after(async () => {
  for (const dir of scratch) await rm(dir, { recursive: true, force: true });
});

async function makeRepo(files) {
  const dir = await mkdtemp(join(tmpdir(), "gp-graph-"));
  scratch.push(dir);
  for (const [name, text] of Object.entries(files)) {
    await mkdir(dirname(join(dir, name)), { recursive: true });
    await writeFile(join(dir, name), text);
  }
  return dir;
}

/**
 * Line-based stand-in for document.mjs checkDocument.
 *
 * In a workflow, "- uses:" is a step action and a bare "uses:" a job-level
 * workflow call; in action metadata every "uses:" is an action. A line with
 * "retries:" or "bad:" yields an invalid diagnostic, "schedule:" an
 * unsupported one, and "#invalid N" or "#unsupported N" yields N of that kind.
 * Records every call in `calls` when given.
 */
function standIn(calls) {
  return async function checkDocument(file, bytes, kind) {
    assert.ok(Buffer.isBuffer(bytes));
    calls?.push(`${kind}:${file}`);
    const diagnostics = [];
    const references = [];
    let job = "j";
    let step = 0;
    const lines = bytes.toString("utf8").split("\n");
    lines.forEach((line, index) => {
      const lineNo = index + 1;
      let m;
      if ((m = /^ {2}([A-Za-z0-9_-]+):\s*$/.exec(line))) {
        job = m[1];
        step = 0;
      } else if ((m = /^(\s*)- uses: (.*)$/.exec(line))) {
        const path = kind === "action" ? `runs.steps[${step++}].uses` : `jobs.${job}.steps[${step++}].uses`;
        references.push({ kind: "action", ref: m[2], file, path, line: lineNo, column: m[1].length + 3 });
      } else if ((m = /^(\s*)uses: (.*)$/.exec(line))) {
        const refKind = kind === "action" ? "action" : "workflow";
        references.push({ kind: refKind, ref: m[2], file, path: `jobs.${job}.uses`, line: lineNo, column: m[1].length + 1 });
      } else if ((m = /^(\s*)(retries|bad|schedule):/.exec(line))) {
        diagnostics.push({
          file, line: lineNo, column: m[1].length + 1, path: `jobs.${job}.${m[2]}`, key: m[2],
          kind: m[2] === "schedule" ? "unsupported" : "invalid", code: `standin_${m[2]}`,
          reason: `stand-in flagged ${m[2]}`, capability: "standin",
        });
      } else if ((m = /^#(invalid|unsupported) (\d+)$/.exec(line))) {
        for (let i = 0; i < Number(m[2]); i++) {
          diagnostics.push({
            file, line: 1000 + i, column: 1, path: `jobs.k${String(i).padStart(4, "0")}`, key: `k${i}`,
            kind: m[1], code: `standin_${m[1]}`, reason: "stand-in bulk", capability: "standin",
          });
        }
      }
    });
    const callable = kind === "workflow" && lines.some((l) => l.includes("workflow_call"));
    return { diagnostics, references, callable };
  };
}

const check = (dir, { root = ROOT, calls, checkDocument } = {}) =>
  validateRepository({ repository: dir, root, checkDocument: checkDocument ?? standIn(calls) });

const sha = (text) => createHash("sha256").update(text).digest("hex");
const codes = (report) => report.diagnostics.map((d) => d.code);
const callable = (body = "") => `on: workflow_call\njobs:\n  w:\n${body}`;
const stepUses = (refs) => `on: push\njobs:\n  build:\n    runs-on: ubuntu-latest\n    steps:\n${refs.map((r) => `      - uses: ${r}\n`).join("")}`;
const composite = 'name: A\nruns:\n  using: composite\n  steps:\n    - run: echo a\n      shell: bash\n';

describe("frozen offline cases with stand-in parsing", () => {
  const ids = [
    "valid-local-reusable-composite",
    "invalid-nested-composite-metadata",
    "invalid-local-workflow-cycle",
    "invalid-missing-local-action",
    "unsupported-unreviewed-remote-action",
  ];
  for (const id of ids) {
    test(id, async () => {
      const c = CASES.find((x) => x.id === id);
      const report = await check(await makeRepo(c.files), { root: c.root });
      assert.equal(report.status, c.status);
      assert.equal(report.diagnostics.length, c.expect.length);
      c.expect.forEach((expected, i) => {
        for (const [k, v] of Object.entries(expected)) assert.equal(report.diagnostics[i][k], v, `${id} ${k}`);
      });
    });
  }
});

describe("valid graph report", () => {
  const files = {
    ".github/workflows/ci.yml":
      "on: push\njobs:\n  call:\n    uses: ./.github/workflows/reuse.yaml\n  build:\n    runs-on: ubuntu-latest\n    steps:\n" +
      `      - uses: actions/upload-artifact@v4\n      - uses: actions/download-artifact@v5\n      - uses: actions/checkout@${CHECKOUT_SHA}\n` +
      "      - uses: ./.github/actions/greet\n      - uses: ./\n      - uses: actions/upload-artifact@v4\n",
    ".github/workflows/reuse.yaml": callable("    runs-on: ubuntu-latest\n    steps:\n      - uses: ./.github/actions/greet\n"),
    ".github/actions/greet/action.yaml": composite,
    "action.yml": composite,
    "unreferenced/action.yml": "bad: never read\n",
  };

  test("lists digests, pins and an executable=false valid status", async () => {
    const calls = [];
    const report = await check(await makeRepo(files), { calls });
    assert.deepEqual(Object.keys(report), ["version", "status", "executable", "files", "pins", "diagnostics"]);
    assert.equal(report.version, 1);
    assert.equal(report.status, "valid");
    assert.equal(report.executable, false);
    assert.deepEqual(report.diagnostics, []);
    const expectedFiles = [".github/actions/greet/action.yaml", ".github/workflows/ci.yml", ".github/workflows/reuse.yaml", "action.yml"];
    assert.deepEqual(
      report.files,
      expectedFiles.map((f) => ({ file: f, sha256: sha(files[f]), bytes: Buffer.byteLength(files[f]) })),
    );
    assert.deepEqual(report.pins, [
      { ref: "actions/checkout@" + CHECKOUT_SHA, commit: CHECKOUT_SHA },
      { ref: "actions/download-artifact@v5", commit: DOWNLOAD_V5 },
      { ref: "actions/upload-artifact@v4", commit: UPLOAD_V4 },
    ]);
    // One parse per file and kind even though greet is reached twice.
    assert.deepEqual([...calls].sort(), [
      "action:.github/actions/greet/action.yaml",
      "action:action.yml",
      "workflow:.github/workflows/ci.yml",
      "workflow:.github/workflows/reuse.yaml",
    ]);
  });

  test("is deterministic across calls and leaks no host path", async () => {
    const dir = await makeRepo({
      ...files,
      ".github/workflows/reuse.yaml": callable("    bad: x\n    steps:\n      - uses: example/one@v1\n      - uses: ./.github/actions/none\n"),
    });
    const first = JSON.stringify(await check(dir));
    const second = JSON.stringify(await check(dir));
    assert.equal(first, second);
    assert.ok(!first.includes(dir), "report contains the temporary directory");
    assert.ok(!first.includes(tmpdir()), "report contains the temporary root");
    const parsed = JSON.parse(first);
    assert.equal(parsed.status, "invalid");
    for (const d of parsed.diagnostics) {
      assert.deepEqual(Object.keys(d), ["file", "line", "column", "path", "key", "kind", "code", "reason", "capability"]);
    }
  });
});

describe("reference destinations", () => {
  const actionCases = [
    ["./../outside", "invalid", "path_escape"],
    ["./.github/actions/../actions/x", "invalid", "path_escape"],
    ["../x", "invalid", "path_escape"],
    [".github/actions/x", "invalid", "path_escape"],
    ["/abs/action", "invalid", "path_absolute"],
    ["./.github\\actions\\x", "invalid", "path_backslash"],
    ["./.github/actions/$HOME", "invalid", "path_expansion"],
    ["./.github/actions/x/", "invalid", "path_empty_segment"],
    ["./.github//actions/x", "invalid", "path_empty_segment"],
    ["./.github/actions/x@v1", "invalid", "local_version"],
    ["not-a-reference", "invalid", "uses_malformed"],
    ["docker://alpine:3.20", "unsupported", "action_docker"],
    ["actions/upload-artifact@${{ matrix.v }}", "unsupported", "uses_dynamic"],
    ["actions/download-artifact@v4", "unsupported", "action_unreviewed"],
    ["actions/upload-artifact@v5", "unsupported", "action_unreviewed"],
    ["actions/checkout@v4", "unsupported", "action_unreviewed"],
    ["Actions/upload-artifact@v4", "unsupported", "action_unreviewed"],
    ["./.github/actions/absent", "invalid", "action_not_found"],
  ];
  for (const [ref, status, code] of actionCases) {
    test(`step uses ${ref}`, async () => {
      const report = await check(await makeRepo({ [ROOT]: stepUses([ref]) }));
      assert.equal(report.status, status);
      assert.deepEqual(codes(report), [code]);
      const [d] = report.diagnostics;
      assert.deepEqual(
        [d.file, d.line, d.column, d.path, d.key, d.kind],
        [ROOT, 6, 9, "jobs.build.steps[0].uses", "uses", status],
      );
      assert.deepEqual(report.pins, []);
    });
  }

  const workflowCases = [
    ["./.github/workflows/sub/r.yml", "invalid", "workflow_path_invalid"],
    ["./.github/workflows/r.json", "invalid", "workflow_path_invalid"],
    ["./.github/workflows/.yml", "invalid", "workflow_path_invalid"],
    ["./.github/actions/greet", "invalid", "workflow_path_invalid"],
    ["./.github/workflows/r.yml@main", "invalid", "local_version"],
    ["./.github/workflows/../workflows/r.yml", "invalid", "path_escape"],
    ["./.github/workflows/absent.yml", "invalid", "workflow_not_found"],
    ["octo/repo/.github/workflows/r.yml@v1", "unsupported", "workflow_remote"],
    ["octo/repo/.github/workflows/r.yaml@feature/ci", "unsupported", "workflow_remote"],
    ["actions/upload-artifact@v4", "invalid", "workflow_path_invalid"],
    ["octo/repo/.github/workflows/sub/r.yml@v1", "invalid", "workflow_path_invalid"],
    ["octo/repo/.github/workflows/r.json@v1", "invalid", "workflow_path_invalid"],
    ["docker://alpine:3.20", "invalid", "uses_malformed"],
  ];
  for (const [ref, status, code] of workflowCases) {
    test(`job uses ${ref}`, async () => {
      const report = await check(await makeRepo({ [ROOT]: `on: push\njobs:\n  call:\n    uses: ${ref}\n` }));
      assert.equal(report.status, status);
      assert.deepEqual(codes(report), [code]);
      const [d] = report.diagnostics;
      assert.deepEqual([d.file, d.line, d.column, d.path, d.key], [ROOT, 4, 5, "jobs.call.uses", "uses"]);
    });
  }

  test("a local call requires workflow_call and still traverses the callee", async () => {
    const report = await check(await makeRepo({
      [ROOT]: "on: push\njobs:\n  call:\n    uses: ./.github/workflows/plain.yml\n",
      ".github/workflows/plain.yml": "on: push\njobs:\n  p:\n    steps:\n      - uses: ./.github/actions/absent\n",
    }));
    assert.equal(report.status, "invalid");
    assert.deepEqual(report.diagnostics.map((d) => [d.file, d.line, d.code]), [
      [ROOT, 4, "workflow_not_callable"],
      [".github/workflows/plain.yml", 5, "action_not_found"],
    ]);
  });

  test("both action.yml and action.yaml are ambiguous", async () => {
    const report = await check(await makeRepo({
      [ROOT]: stepUses(["./.github/actions/dual"]),
      ".github/actions/dual/action.yml": composite,
      ".github/actions/dual/action.yaml": composite,
    }));
    assert.deepEqual(codes(report), ["action_metadata_ambiguous"]);
    assert.equal(report.diagnostics[0].file, ROOT);
  });

  test("invalid outranks unsupported and traversal continues past unsupported callees", async () => {
    const report = await check(await makeRepo({
      [ROOT]: "on: push\njobs:\n  call:\n    uses: ./.github/workflows/r.yml\n",
      ".github/workflows/r.yml": callable("    schedule:\n    steps:\n      - uses: example/x@v1\n      - uses: ./.github/actions/a\n"),
      ".github/actions/a/action.yml": "runs:\n  steps:\n    - uses: ./.github/actions/gone\n",
    }));
    assert.equal(report.status, "invalid");
    assert.deepEqual(report.diagnostics.map((d) => [d.file, d.line, d.kind, d.code]), [
      [".github/actions/a/action.yml", 3, "invalid", "action_not_found"],
      [".github/workflows/r.yml", 4, "unsupported", "standin_schedule"],
      [".github/workflows/r.yml", 6, "unsupported", "action_unreviewed"],
    ]);
  });
});

describe("snapshot boundaries", () => {
  test("rejects a symlinked directory, symlinked metadata and nonregular metadata", async () => {
    const dir = await makeRepo({
      [ROOT]: stepUses(["./.github/actions/linked", "./.github/actions/filelink", "./.github/actions/dirmeta"]),
      "real/action.yml": composite,
      ".github/actions/filelink/target.yml": composite,
    });
    await symlink(join(dir, "real"), join(dir, ".github/actions/linked"));
    await symlink("target.yml", join(dir, ".github/actions/filelink/action.yml"));
    await mkdir(join(dir, ".github/actions/dirmeta/action.yml"), { recursive: true });
    const report = await check(dir);
    assert.deepEqual(report.diagnostics.map((d) => [d.line, d.code]), [
      [6, "path_symlink"],
      [7, "path_symlink"],
      [8, "file_not_regular"],
    ]);
    assert.ok(!JSON.stringify(report).includes(dir));
  });

  test("rejects a FIFO without blocking", async (t) => {
    const dir = await makeRepo({ [ROOT]: stepUses(["./.github/actions/fifo"]) });
    await mkdir(join(dir, ".github/actions/fifo"), { recursive: true });
    const made = spawnSync("mkfifo", [join(dir, ".github/actions/fifo/action.yml")]);
    if (made.status !== 0) return t.skip("mkfifo unavailable");
    assert.deepEqual(codes(await check(dir)), ["file_not_regular"]);
  });

  test("rejects a symlinked callee workflow and a symlinked root", async () => {
    const dir = await makeRepo({
      [ROOT]: "on: push\njobs:\n  call:\n    uses: ./.github/workflows/link.yml\n",
      ".github/workflows/real.yml": callable(),
    });
    await symlink("real.yml", join(dir, ".github/workflows/link.yml"));
    await symlink("ci.yml", join(dir, ".github/workflows/root.yml"));
    assert.deepEqual(codes(await check(dir)), ["path_symlink"]);
    const rootReport = await check(dir, { root: ".github/workflows/root.yml" });
    assert.deepEqual(rootReport.diagnostics.map((d) => [d.file, d.line, d.column, d.path, d.key, d.code]), [
      [".github/workflows/root.yml", 1, 1, "$", "$", "path_symlink"],
    ]);
    assert.deepEqual(rootReport.files, []);
  });

  test("a missing root is an invalid result, not a setup error", async () => {
    const report = await check(await makeRepo({}), { root: ".github/workflows/none.yaml" });
    assert.equal(report.status, "invalid");
    assert.deepEqual(codes(report), ["file_not_found"]);
  });

  for (const root of ["ci.yml", "./.github/workflows/ci.yml", ".github/workflows/sub/ci.yml", ".github/workflows/ci.json", "/etc/ci.yml", ".github\\workflows\\ci.yml", ".github/workflows/../workflows/ci.yml", ".github/workflows/.yml"]) {
    test(`root spelling ${root} is a setup error`, async () => {
      await assert.rejects(check(await makeRepo({ [ROOT]: "on: push\n" }), { root }), (e) => e instanceof ValidationSetupError && e.code === "root_invalid");
    });
  }

  test("a repository that is not a directory is a setup error", async () => {
    const dir = await makeRepo({ "file.txt": "x" });
    await assert.rejects(check(join(dir, "file.txt")), (e) => e instanceof ValidationSetupError && e.code === "repository_invalid");
    await assert.rejects(check(join(dir, "absent")), (e) => e instanceof ValidationSetupError && e.code === "repository_invalid");
  });
});

describe("cycles, diamonds and depth", () => {
  test("detects active cycles through a diamond and parses each file once", async () => {
    const calls = [];
    const report = await check(await makeRepo({
      [ROOT]: "on: push\njobs:\n  a:\n    uses: ./.github/workflows/a.yml\n  b:\n    uses: ./.github/workflows/b.yml\n",
      ".github/workflows/a.yml": callable("    uses: ./.github/workflows/c.yml\n"),
      ".github/workflows/b.yml": callable("    uses: ./.github/workflows/c.yml\n"),
      ".github/workflows/c.yml": callable("    bad: 1\n  x:\n    uses: ./.github/workflows/b.yml\n"),
    }), { calls });
    assert.deepEqual(report.diagnostics.map((d) => [d.file, d.line, d.code]), [
      [".github/workflows/b.yml", 4, "reference_cycle"],
      [".github/workflows/c.yml", 4, "standin_bad"],
      [".github/workflows/c.yml", 6, "reference_cycle"],
    ]);
    assert.equal(calls.length, 4);
    assert.equal(new Set(calls).size, 4);
  });

  test("a self-call is a cycle at its uses", async () => {
    const report = await check(await makeRepo({
      [ROOT]: "on: push\njobs:\n  a:\n    uses: ./.github/workflows/s.yml\n",
      ".github/workflows/s.yml": callable("    uses: ./.github/workflows/s.yml\n"),
    }));
    assert.deepEqual(report.diagnostics.map((d) => [d.file, d.code]), [[".github/workflows/s.yml", "reference_cycle"]]);
  });

  const chain = (levels) => {
    const files = { [ROOT]: "on: push\njobs:\n  a:\n    uses: ./.github/workflows/w1.yml\n" };
    for (let i = 1; i <= levels; i++) {
      files[`.github/workflows/w${i}.yml`] = callable(i < levels ? `    uses: ./.github/workflows/w${i + 1}.yml\n` : "");
    }
    return files;
  };

  test(`accepts exactly ${LIMITS.depth} dependency levels`, async () => {
    assert.equal(LIMITS.depth, 10);
    const report = await check(await makeRepo(chain(10)));
    assert.equal(report.status, "valid");
    assert.equal(report.files.length, 11);
  });

  test("refuses the eleventh dependency level at the calling uses", async () => {
    const report = await check(await makeRepo(chain(11)));
    assert.deepEqual(report.diagnostics.map((d) => [d.file, d.line, d.code]), [[".github/workflows/w10.yml", 4, "depth_limit"]]);
    assert.ok(!report.files.some((f) => f.file === ".github/workflows/w11.yml"));
  });

  test("checks depth again when a shared callee is reached by a longer path", async () => {
    const calls = [];
    const files = {
      [ROOT]: "on: push\njobs:\n  s:\n    uses: ./.github/workflows/short.yml\n  l:\n    uses: ./.github/workflows/l1.yml\n",
      ".github/workflows/short.yml": callable("    uses: ./.github/workflows/x.yml\n"),
      ".github/workflows/x.yml": callable("    uses: ./.github/workflows/y.yml\n"),
      ".github/workflows/y.yml": callable(),
    };
    for (let i = 1; i <= 9; i++) {
      files[`.github/workflows/l${i}.yml`] = callable(`    uses: ./.github/workflows/${i < 9 ? `l${i + 1}` : "x"}.yml\n`);
    }
    const report = await check(await makeRepo(files), { calls });
    assert.deepEqual(report.diagnostics.map((d) => [d.file, d.line, d.code]), [[".github/workflows/x.yml", 4, "depth_limit"]]);
    assert.equal(calls.filter((c) => c.endsWith("/x.yml")).length, 1);
  });
});

describe("graph limits", () => {
  test(`counts duplicate references up to ${LIMITS.references}`, async () => {
    assert.equal(LIMITS.references, 256);
    const ok = await check(await makeRepo({ [ROOT]: stepUses(Array(256).fill("actions/upload-artifact@v4")) }));
    assert.equal(ok.status, "valid");
    assert.equal(ok.pins.length, 1);
    const over = await check(await makeRepo({ [ROOT]: stepUses(Array(257).fill("actions/upload-artifact@v4")) }));
    assert.deepEqual(over.diagnostics.map((d) => [d.line, d.code]), [[6 + 256, "reference_limit"]]);
  });

  test("references reached twice through a shared callee count twice", async () => {
    const body = (n) => callable(`    steps:\n${"      - uses: actions/upload-artifact@v4\n".repeat(n)}`);
    const report = await check(await makeRepo({
      [ROOT]: "on: push\njobs:\n  a:\n    uses: ./.github/workflows/s.yml\n  b:\n    uses: ./.github/workflows/s.yml\n",
      ".github/workflows/s.yml": body(127),
    }));
    // 2 root calls + 2 * 127 callee references = 256.
    assert.equal(report.status, "valid");
    const over = await check(await makeRepo({
      [ROOT]: "on: push\njobs:\n  a:\n    uses: ./.github/workflows/s.yml\n  b:\n    uses: ./.github/workflows/s.yml\n",
      ".github/workflows/s.yml": body(128),
    }));
    assert.deepEqual(codes(over), ["reference_limit"]);
  });

  test(`refuses the file after ${LIMITS.files} at its uses`, async () => {
    assert.equal(LIMITS.files, 32);
    const files = (n) => {
      const out = { [ROOT]: stepUses(Array.from({ length: n }, (_, i) => `./a${i}`)) };
      for (let i = 0; i < n; i++) out[`a${i}/action.yml`] = composite;
      return out;
    };
    const ok = await check(await makeRepo(files(31)));
    assert.equal(ok.status, "valid");
    assert.equal(ok.files.length, 32);
    const over = await check(await makeRepo(files(32)));
    assert.deepEqual(over.diagnostics.map((d) => [d.line, d.code]), [[6 + 31, "file_limit"]]);
    assert.equal(over.files.length, 32);
  });

  const padded = (size) => {
    const head = composite;
    return head + "#".repeat(size - Buffer.byteLength(head) - 1) + "\n";
  };

  test(`accepts ${LIMITS.fileBytes} bytes per file and refuses one more`, async () => {
    assert.equal(LIMITS.fileBytes, 256 * 1024);
    const ok = await check(await makeRepo({ [ROOT]: stepUses(["./a"]), "a/action.yml": padded(256 * 1024) }));
    assert.equal(ok.status, "valid");
    const over = await check(await makeRepo({ [ROOT]: stepUses(["./a"]), "a/action.yml": padded(256 * 1024 + 1) }));
    assert.deepEqual(over.diagnostics.map((d) => [d.file, d.line, d.code]), [[ROOT, 6, "file_too_large"]]);
    const root = await check(await makeRepo({ [ROOT]: padded(256 * 1024 + 1) }));
    assert.deepEqual(root.diagnostics.map((d) => [d.file, d.path, d.code]), [[ROOT, "$", "file_too_large"]]);
  });

  test(`refuses the file that passes ${LIMITS.totalBytes} total bytes`, async () => {
    assert.equal(LIMITS.totalBytes, 1024 * 1024);
    const files = { [ROOT]: stepUses(["./a0", "./a1", "./a2", "./a3"]) };
    for (let i = 0; i < 4; i++) files[`a${i}/action.yml`] = padded(256 * 1024 - (i === 3 ? Buffer.byteLength(files[ROOT]) : 0));
    // Root plus three full files plus a fourth trimmed by the root size is exactly the cap.
    assert.equal((await check(await makeRepo(files))).status, "valid");
    files["a3/action.yml"] = padded(256 * 1024 - Buffer.byteLength(files[ROOT]) + 1);
    const over = await check(await makeRepo(files));
    assert.deepEqual(over.diagnostics.map((d) => [d.line, d.code]), [[9, "total_bytes_limit"]]);
  });

  test("refuses every file past the total budget and lists only the accepted ones", async () => {
    const refs = Array.from({ length: 8 }, (_, i) => `./b${i}`);
    const files = { [ROOT]: stepUses(refs) };
    for (let i = 0; i < 8; i++) files[`b${i}/action.yml`] = padded(200 * 1024);
    const report = await check(await makeRepo(files));
    // Root plus five 200 KiB files fit in 1 MiB; the sixth would not.
    assert.deepEqual(report.files.map((f) => f.file), [ROOT, "b0/action.yml", "b1/action.yml", "b2/action.yml", "b3/action.yml", "b4/action.yml"]);
    assert.equal(report.files.reduce((n, f) => n + f.bytes, 0), Buffer.byteLength(files[ROOT]) + 5 * 200 * 1024);
    assert.deepEqual(report.diagnostics.map((d) => [d.line, d.code]), [[11, "total_bytes_limit"], [12, "total_bytes_limit"], [13, "total_bytes_limit"]]);
  });

  test(`keeps ${LIMITS.diagnostics} diagnostics including a visible overflow`, async () => {
    assert.equal(LIMITS.diagnostics, 100);
    const exact = await check(await makeRepo({ [ROOT]: "#invalid 100\n" }));
    assert.equal(exact.diagnostics.length, 100);
    assert.ok(!codes(exact).includes("diagnostic_limit"));

    const over = await check(await makeRepo({ [ROOT]: "#invalid 150\n" }));
    assert.equal(over.status, "invalid");
    assert.equal(over.diagnostics.length, 100);
    const last = over.diagnostics.at(-1);
    assert.deepEqual([last.code, last.kind, last.file], ["diagnostic_limit", "invalid", ROOT]);
    assert.match(last.reason, /\b51\b/);
    assert.equal(over.diagnostics[98].path, "jobs.k0098");

    const unsupported = await check(await makeRepo({ [ROOT]: "#unsupported 150\n" }));
    assert.equal(unsupported.status, "unsupported");
    assert.equal(unsupported.diagnostics.at(-1).kind, "unsupported");

    // A dropped invalid diagnostic still decides the status and the overflow kind.
    const mixed = await check(await makeRepo({
      [ROOT]: "#unsupported 120\non: push\njobs:\n  call:\n    uses: ./.github/workflows/z.yml\n",
      ".github/workflows/z.yml": callable("    bad: 1\n"),
    }));
    assert.equal(mixed.status, "invalid");
    assert.equal(mixed.diagnostics.at(-1).kind, "invalid");
  });
});

describe("document checker contract", () => {
  const ok = { diagnostics: [], references: [], callable: false };
  const broken = [
    ["non-object result", async () => null],
    ["missing callable", async () => ({ diagnostics: [], references: [] })],
    ["zero line", async (file) => ({ ...ok, diagnostics: [{ file, line: 0, column: 1, path: "a", key: "a", kind: "invalid", code: "c", reason: "r", capability: "x" }] })],
    ["unknown kind", async (file) => ({ ...ok, diagnostics: [{ file, line: 1, column: 1, path: "a", key: "a", kind: "error", code: "c", reason: "r", capability: "x" }] })],
    ["empty reason", async (file) => ({ ...ok, diagnostics: [{ file, line: 1, column: 1, path: "a", key: "a", kind: "invalid", code: "c", reason: "", capability: "x" }] })],
    ["foreign file", async () => ({ ...ok, diagnostics: [{ file: "other.yml", line: 1, column: 1, path: "a", key: "a", kind: "invalid", code: "c", reason: "r", capability: "x" }] })],
    ["bad reference kind", async (file) => ({ ...ok, references: [{ kind: "job", ref: "./x", file, path: "a", line: 1, column: 1 }] })],
    ["non-array inputs", async () => ({ ...ok, inputs: {} })],
    ["input without a boolean required", async () => ({ ...ok, inputs: [{ name: "a", required: "yes", type: "string" }] })],
    ["supplied inputs on an action reference", async (file) => ({ ...ok, references: [{ kind: "action", ref: "./x", file, path: "a", line: 1, column: 1, with: [] }] })],
    ["non-array secrets", async () => ({ ...ok, secrets: {} })],
    ["secret without a boolean required", async () => ({ ...ok, secrets: [{ name: "a", required: 1 }] })],
    ["passed secrets on an action reference", async (file) => ({ ...ok, references: [{ kind: "action", ref: "./x", file, path: "a", line: 1, column: 1, secrets: [] }] })],
    ["passed secret with an unusual source", async (file) => ({ ...ok, references: [{ kind: "workflow", ref: "./.github/workflows/x.yml", file, path: "a", line: 1, column: 1, secrets: [{ name: "a", path: "a.secrets.a", line: 1, column: 1, source: "x.y" }] }] })],
    ["supplied input with an unknown type", async (file) => ({ ...ok, references: [{ kind: "workflow", ref: "./.github/workflows/x.yml", file, path: "a", line: 1, column: 1, with: [{ name: "a", path: "a.with.a", line: 1, column: 1, type: "date" }] }] })],
  ];
  for (const [name, checkDocument] of broken) {
    test(`rejects ${name}`, async () => {
      await assert.rejects(check(await makeRepo({ [ROOT]: "on: push\n" }), { checkDocument }), (e) => e instanceof ValidationSetupError && e.code === "checker_contract");
    });
  }

  test("input checks need details from both the call and the callee", async () => {
    const files = { [ROOT]: "on: push\njobs:\n  call:\n    uses: ./.github/workflows/r.yml\n", ".github/workflows/r.yml": callable() };
    const details = (withCall, withCallee) => async (file, bytes, kind) => {
      const r = await standIn()(file, bytes, kind);
      if (withCall) r.references = r.references.map((x) => ({ ...x, with: [] }));
      if (withCallee && file !== ROOT) r.inputs = [{ name: "need", required: true, type: "string" }];
      return r;
    };
    assert.equal((await check(await makeRepo(files), { checkDocument: details(false, true) })).status, "valid");
    assert.equal((await check(await makeRepo(files), { checkDocument: details(true, false) })).status, "valid");
    const both = await check(await makeRepo(files), { checkDocument: details(true, true) });
    assert.deepEqual(both.diagnostics.map((d) => [d.file, d.line, d.code, d.reason]), [[ROOT, 4, "input_required", ".github/workflows/r.yml requires input need, which this call does not provide"]]);
  });

  test("a throwing checker is a setup error without its message", async () => {
    const dir = await makeRepo({ [ROOT]: "on: push\n" });
    await assert.rejects(
      check(dir, { checkDocument: async () => { throw new Error(`boom at ${dir}`); } }),
      (e) => e instanceof ValidationSetupError && e.code === "checker_failed" && !e.message.includes(dir),
    );
  });
});

describe("validate.mjs command", () => {
  const run = (args) => spawnSync(process.execPath, [CLI, ...args], { encoding: "utf8", timeout: 30_000 });
  const oneJson = (stdout) => {
    const lines = stdout.split("\n").filter(Boolean);
    assert.equal(lines.length, 1, stdout);
    return JSON.parse(lines[0]);
  };

  test("misuse exits 2 with one JSON error and no execution", async () => {
    const dir = await makeRepo({ [ROOT]: "on: push\n" });
    for (const args of [[], [dir], [dir, ROOT, "extra"], [dir, "ci.yml"], [join(dir, "absent"), ROOT]]) {
      const res = run(args);
      assert.equal(res.status, 2, `${args.length} args: ${res.stderr}`);
      const report = oneJson(res.stdout);
      assert.equal(report.version, 1);
      assert.equal(report.executable, false);
      assert.equal(typeof report.error.code, "string");
      assert.ok(!res.stdout.includes(dir), "error output contains the repository path");
    }
  });

  test("main maps reports to exit codes", async () => {
    const loadChecker = async () => standIn();
    const valid = await main([await makeRepo({ [ROOT]: stepUses(["actions/upload-artifact@v4"]) }), ROOT], { loadChecker });
    assert.equal(valid.code, 0);
    assert.equal(valid.report.status, "valid");
    const invalid = await main([await makeRepo({ [ROOT]: stepUses(["./absent", "example/x@v1"]) }), ROOT], { loadChecker });
    assert.deepEqual([invalid.code, invalid.report.status], [1, "invalid"]);
    const unsupported = await main([await makeRepo({ [ROOT]: stepUses(["example/x@v1"]) }), ROOT], { loadChecker });
    assert.deepEqual([unsupported.code, unsupported.report.status], [1, "unsupported"]);
  });

  test("main reports a missing root workflow as a setup error", async () => {
    const loadChecker = async () => standIn();
    const dir = await makeRepo({ [ROOT]: "on: push\n" });
    const missing = await main([dir, ".github/workflows/absent.yml"], { loadChecker });
    assert.deepEqual(missing, {
      code: 2,
      report: { version: 1, executable: false, error: { code: "root_not_found", reason: ".github/workflows/absent.yml does not exist in the repository" } },
    });
    // A file where a directory should be is the same missing path.
    const blocked = await main([await makeRepo({ ".github": "x" }), ROOT], { loadChecker });
    assert.deepEqual([blocked.code, blocked.report.error?.code], [2, "root_not_found"]);
  });

  test("main keeps missing dependencies, invalid data and symlinks as invalid results", async () => {
    const loadChecker = async () => standIn();
    const cases = [
      [{ [ROOT]: stepUses(["./absent"]) }, "action_not_found"],
      [{ [ROOT]: "on: push\njobs:\n  call:\n    uses: ./.github/workflows/absent.yml\n" }, "workflow_not_found"],
      [{ [ROOT]: "on: push\njobs:\n  build:\n    bad: 1\n" }, "standin_bad"],
    ];
    for (const [files, code] of cases) {
      const res = await main([await makeRepo(files), ROOT], { loadChecker });
      assert.deepEqual([res.code, res.report.status, res.report.diagnostics.map((d) => d.code)], [1, "invalid", [code]]);
    }
    const dir = await makeRepo({ [ROOT]: stepUses(["./linked"]), "real/action.yml": composite });
    await symlink(join(dir, "real"), join(dir, "linked"));
    await symlink("ci.yml", join(dir, ".github/workflows/root.yml"));
    const linkedDependency = await main([dir, ROOT], { loadChecker });
    assert.deepEqual([linkedDependency.code, codes(linkedDependency.report)], [1, ["path_symlink"]]);
    const linkedRoot = await main([dir, ".github/workflows/root.yml"], { loadChecker });
    assert.deepEqual([linkedRoot.code, codes(linkedRoot.report)], [1, ["path_symlink"]]);
    const dirRoot = await makeRepo({});
    await mkdir(join(dirRoot, ROOT), { recursive: true });
    const directory = await main([dirRoot, ROOT], { loadChecker });
    assert.deepEqual([directory.code, codes(directory.report)], [1, ["file_not_regular"]]);
  });

  test("main reports a missing or failing checker as a setup error", async () => {
    const dir = await makeRepo({ [ROOT]: "on: push\n" });
    const missing = await main([dir, ROOT], { loadChecker: async () => { throw new ValidationSetupError("checker_missing", "document.mjs is not available"); } });
    assert.equal(missing.code, 2);
    assert.deepEqual(missing.report, { version: 1, executable: false, error: { code: "checker_missing", reason: "document.mjs is not available" } });
    const failing = await main([dir, ROOT], { loadChecker: async () => async () => { throw new Error("x"); } });
    assert.deepEqual([failing.code, failing.report.error.code], [2, "checker_failed"]);
  });
});

// Linux-only: /proc/self/io rchar counts every byte this process read, so it
// shows whether refused files were read before the budget check. Kept apart
// from the portable tests above and skipped where the counter is missing.
describe("read budget measured by the kernel", () => {
  const rchar = () => {
    try {
      return Number(/^rchar: (\d+)$/m.exec(readFileSync("/proc/self/io", "utf8"))[1]);
    } catch {
      return null;
    }
  };

  test("files past the total budget are refused without reading them", async (t) => {
    if (rchar() === null) return t.skip("/proc/self/io unavailable");
    const refs = Array.from({ length: 8 }, (_, i) => `./b${i}`);
    const files = { [ROOT]: stepUses(refs) };
    for (let i = 0; i < 8; i++) files[`b${i}/action.yml`] = composite + "#".repeat(200 * 1024 - Buffer.byteLength(composite) - 1) + "\n";
    const dir = await makeRepo(files);
    const before = rchar();
    const report = await check(dir);
    const read = rchar() - before;
    const accepted = report.files.reduce((n, f) => n + f.bytes, 0);
    assert.equal(report.files.length, 6);
    assert.ok(read >= accepted, `read ${read} bytes, accepted ${accepted}`);
    // The slack covers reading /proc/self/io itself; one more refused 200 KiB
    // file read in full would exceed it many times over.
    assert.ok(read <= LIMITS.totalBytes + 16 * 1024, `read ${read} bytes for a ${LIMITS.totalBytes} byte budget`);
  });
});
