// Acceptance tests for the offline workflow checker (plan: "Offline workflow
// validation", items 1 and 5). They drive the real command through
// `node validate.mjs REPOSITORY WORKFLOW` and check only the public report
// contract, never code or reason wording. Graph and bound unit tests belong to
// the parser and graph owners.
import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ACTIONS = path.resolve(HERE, '..');
const CLI = path.join(HERE, 'validate.mjs');
const REPOS = path.join(ACTIONS, 'spike', 'repos');
const readJson = (p) => JSON.parse(fs.readFileSync(p, 'utf8'));
const CASES = readJson(path.join(HERE, 'cases.json'));
const MANIFEST = readJson(path.join(ACTIONS, 'compatibility', 'manifest.json'));
const REFUSALS = readJson(path.join(ACTIONS, 'spike', 'negative', 'refusals.json'));
// Keys the frozen M0 refusal fixtures list that later milestones support. The fixtures stay
// byte-identical; these keys are expected to validate instead of being refused.
const NOW_SUPPORTED = new Set(['concurrency']);
const stillRefused = (p) => !NOW_SUPPORTED.has(p.split('.').pop());
const REFUSALS_R3 = readJson(path.join(ACTIONS, 'spike', 'negative', 'refusals-r3.json'));

const TIMEOUT_MS = 20_000;
const FIELDS_TEXT = ['file', 'path', 'key', 'kind', 'code', 'reason', 'capability'];
const sha256 = (bytes) => createHash('sha256').update(bytes).digest('hex');

const tempRoots = [];
after(() => {
  for (const dir of tempRoots) fs.rmSync(dir, { recursive: true, force: true });
});

/** Create a fresh temporary repository from {relativePath: text|Buffer}; removed after the run. */
function makeRepo(files) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'gp-validate-'));
  tempRoots.push(root);
  for (const [rel, content] of Object.entries(files)) {
    const target = path.join(root, rel);
    fs.mkdirSync(path.dirname(target), { recursive: true });
    fs.writeFileSync(target, content);
  }
  return root;
}

/** Map every regular file below root to its digest, to prove the command changed nothing. */
function snapshot(root) {
  const out = {};
  const walk = (dir) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) walk(full);
      else out[path.relative(root, full)] = sha256(fs.readFileSync(full));
    }
  };
  walk(root);
  return out;
}

/** Run the command with exactly the two documented arguments, from an unrelated directory. */
function runCli(args) {
  const cwd = makeRepo({});
  const result = spawnSync(process.execPath, [CLI, ...args], {
    cwd,
    encoding: 'utf8',
    input: '',
    timeout: TIMEOUT_MS,
    killSignal: 'SIGKILL',
    maxBuffer: 8 * 1024 * 1024,
    env: { PATH: process.env.PATH ?? '', LANG: 'C' },
  });
  assert.equal(result.error, undefined, `command did not finish: ${result.error}`);
  assert.equal(result.signal, null, 'command was killed');
  return result;
}

/**
 * Validate one workflow and check every contract rule that holds for any report.
 * Returns the parsed report and raw stdout.
 */
function validate(repoRoot, workflow, expectedStatus) {
  const before = snapshot(repoRoot);
  const result = runCli([repoRoot, workflow]);
  assert.deepEqual(snapshot(repoRoot), before, 'the command must not change the repository');
  const detail = `exit ${result.status}\nstdout: ${result.stdout}\nstderr: ${result.stderr}`;
  assert.equal(result.status, expectedStatus === 'valid' ? 0 : 1, detail);

  let report;
  assert.doesNotThrow(() => { report = JSON.parse(result.stdout); }, `stdout is one JSON report\n${detail}`);
  assert.equal(typeof report, 'object');
  assert.ok(report && !Array.isArray(report));
  assert.equal(report.version, 1);
  assert.equal(report.status, expectedStatus, detail);
  assert.equal(report.executable, false);
  assert.ok(Array.isArray(report.files) && Array.isArray(report.pins) && Array.isArray(report.diagnostics));

  for (const host of [repoRoot, os.tmpdir(), os.homedir(), ACTIONS]) {
    assert.ok(!result.stdout.includes(host), `report leaks host path ${host}`);
  }

  const seen = new Set();
  for (const entry of report.files) {
    assert.deepEqual(Object.keys(entry).sort(), ['bytes', 'file', 'sha256']);
    assertRepoRelative(entry.file);
    assert.ok(!seen.has(entry.file), `duplicate file ${entry.file}`);
    seen.add(entry.file);
    const bytes = fs.readFileSync(path.join(repoRoot, entry.file));
    assert.equal(entry.sha256, sha256(bytes), `digest of ${entry.file}`);
    assert.equal(entry.bytes, bytes.length, `size of ${entry.file}`);
  }
  assert.ok(seen.has(workflow), 'files include the requested workflow');

  for (const pin of report.pins) {
    assert.deepEqual(Object.keys(pin).sort(), ['commit', 'ref']);
    assert.match(pin.ref, /^[\w.-]+\/[\w.-]+(\/[^@\s]+)?@\S+$/);
    assert.match(pin.commit, /^[0-9a-f]{40}$/);
  }

  for (const d of report.diagnostics) {
    for (const field of FIELDS_TEXT) {
      assert.equal(typeof d[field], 'string', `diagnostic ${field} is a string: ${JSON.stringify(d)}`);
      assert.ok(d[field].length > 0, `diagnostic ${field} is nonempty: ${JSON.stringify(d)}`);
    }
    for (const field of ['line', 'column']) {
      assert.ok(Number.isInteger(d[field]) && d[field] >= 1, `diagnostic ${field} is one-based: ${JSON.stringify(d)}`);
    }
    assert.ok(['invalid', 'unsupported'].includes(d.kind), `diagnostic kind: ${d.kind}`);
    assertRepoRelative(d.file);
    assertLocationExists(repoRoot, d);
  }

  const kinds = new Set(report.diagnostics.map((d) => d.kind));
  if (expectedStatus === 'valid') assert.deepEqual(report.diagnostics, []);
  if (expectedStatus === 'invalid') assert.ok(kinds.has('invalid'), 'invalid status names an invalid diagnostic');
  if (expectedStatus === 'unsupported') assert.deepEqual([...kinds], ['unsupported']);
  return { report, stdout: result.stdout };
}

function assertRepoRelative(file) {
  assert.ok(!path.isAbsolute(file) && !file.includes('\\'), `not repository-relative: ${file}`);
  assert.ok(!file.split('/').includes('..') && !file.startsWith('./'), `not normalized: ${file}`);
}

/** A diagnostic in an existing file must point at a line and column inside it (EOF allowed). */
function assertLocationExists(repoRoot, d) {
  const full = path.join(repoRoot, d.file);
  if (!fs.existsSync(full)) return;
  const lines = fs.readFileSync(full, 'utf8').split(/\r?\n/);
  assert.ok(d.line <= lines.length, `line ${d.line} beyond ${d.file}`);
  assert.ok(d.column <= lines[d.line - 1].length + 1, `column ${d.column} beyond ${d.file}:${d.line}`);
}

/** The source line of a located diagnostic must contain the key it names. */
function assertKeyOnLine(repoRoot, d) {
  const text = fs.readFileSync(path.join(repoRoot, d.file), 'utf8').split(/\r?\n/)[d.line - 1];
  assert.ok(text.includes(d.key), `${d.file}:${d.line} does not contain ${d.key}: ${text}`);
}

/** Require one diagnostic matching every field of `expected`, of the given kind. */
function findDiagnostic(report, expected, kind) {
  const match = report.diagnostics.find((d) =>
    d.kind === kind && Object.entries(expected).every(([k, v]) => d[k] === v));
  assert.ok(match, `missing ${kind} diagnostic ${JSON.stringify(expected)} in ${JSON.stringify(report.diagnostics)}`);
  return match;
}

const lastKey = (logicalPath) => logicalPath.split('.').pop().replace(/\[\d+\]$/, '');

/** Resolve a reviewed `owner/repo@ref` to its recorded commit from the frozen manifest. */
function manifestPin(ref) {
  const [name, version] = ref.split('@');
  const pin = Object.values(MANIFEST.action_pins).find((p) =>
    p.repository === `https://github.com/${name}` && (p.commit === version || p.requested_major === version));
  assert.ok(pin, `manifest has no reviewed pin for ${ref}`);
  return { ref, commit: pin.commit };
}

const byRef = (a, b) => (a.ref < b.ref ? -1 : a.ref > b.ref ? 1 : 0);

test('frozen cases.json examples produce their expected status and every expected diagnostic', async (t) => {
  assert.equal(CASES.version, 1);
  assert.equal(CASES.cases.length, 20);
  for (const c of CASES.cases) {
    await t.test(c.id, () => {
      const repo = makeRepo(c.files);
      const { report } = validate(repo, c.root, c.status);
      for (const expected of c.expect) {
        const d = findDiagnostic(report, expected, c.status);
        if (expected.key) assertKeyOnLine(repo, d);
      }
      if (c.status === 'valid') {
        assert.deepEqual(report.pins, []);
        assert.deepEqual(report.files.map((f) => f.file).sort(), Object.keys(c.files).sort(), 'valid report lists the whole local closure');
      }
    });
  }
});

const AUTHENTIC = [
  { repo: 'shared-matrix', workflow: '.github/workflows/shared-matrix.yml', metadata: [],
    refs: ['actions/upload-artifact@v4', 'actions/download-artifact@v5'] },
  { repo: 'lifecycle', workflow: '.github/workflows/lifecycle.yml',
    metadata: ['.github/actions/post-recorder/action.yml'],
    refs: ['actions/checkout@11d5960a326750d5838078e36cf38b85af677262'] },
  { repo: 'checkout-composite', workflow: '.github/workflows/checkout-composite.yml',
    metadata: ['.github/actions/digest-file/action.yml'],
    refs: ['actions/checkout@11d5960a326750d5838078e36cf38b85af677262'] },
  { repo: 'cache-probe', workflow: '.github/workflows/cache-probe.yml', metadata: [],
    refs: ['actions/cache@0057852bfaa89a56745cba8c7296529d2fc39830'] },
];

test('authentic spike workflows are valid with raw digests, metadata closure and manifest pins', async (t) => {
  for (const a of AUTHENTIC) {
    await t.test(a.repo, () => {
      const root = path.join(REPOS, a.repo);
      const recorded = MANIFEST.companion_repositories.repositories[a.repo].files;
      const { report, stdout } = validate(root, a.workflow, 'valid');
      const expectedFiles = [a.workflow, ...a.metadata].sort();
      assert.deepEqual(report.files.map((f) => f.file).sort(), expectedFiles);
      for (const entry of report.files) {
        const raw = fs.readFileSync(path.join(root, entry.file));
        assert.equal(entry.sha256, recorded[entry.file].sha256, `${entry.file} matches the frozen manifest`);
        assert.equal(entry.bytes, raw.length);
      }
      assert.deepEqual([...report.pins].sort(byRef), a.refs.map(manifestPin).sort(byRef));
      assert.equal(validate(root, a.workflow, 'valid').stdout, stdout, 'repeated run is byte-identical');
    });
  }
});

test('the same example gives the same report from another location', () => {
  const c = CASES.cases.find((x) => x.id === 'invalid-nested-composite-metadata');
  const first = validate(makeRepo(c.files), c.root, 'invalid').stdout;
  assert.equal(validate(makeRepo(c.files), c.root, 'invalid').stdout, first);
  assert.equal(validate(makeRepo(c.files), c.root, 'invalid').stdout, first);
});

test('revision 1 refusals are unsupported at the frozen path and line', async (t) => {
  assert.equal(REFUSALS.repo, 'negative');
  const root = path.join(REPOS, REFUSALS.repo);
  for (const c of REFUSALS.cases) {
    await t.test(c.id, () => {
      const { report } = validate(root, c.workflow, 'unsupported');
      const keys = (c.keys ?? [{ path: c.expect.path, line: c.expect.line }]).filter((k) => stillRefused(k.path));
      for (const k of keys) {
        const d = findDiagnostic(report, { file: c.workflow, path: k.path, line: k.line, key: lastKey(k.path) }, 'unsupported');
        assertKeyOnLine(root, d);
      }
      assert.equal(report.diagnostics.length, keys.length, 'no unrelated refusal');
      if (c.expect?.network_requests === 0) {
        assert.ok(!report.pins.some((p) => p.ref.startsWith('actions/setup-node@')), 'unreviewed action is not pinned');
      }
    });
  }
});

test('revision 3 inline single-key refusals name exactly their key', async (t) => {
  const inline = REFUSALS_R3.cases.filter((c) => c.inline_workflow);
  assert.equal(inline.length, 5);
  for (const c of inline) {
    await t.test(c.id, () => {
      assert.equal(sha256(Buffer.from(c.inline_workflow, 'utf8')), c.sha256, 'frozen inline bytes');
      const workflow = '.github/workflows/ignored-keys.yml';
      const repo = makeRepo({ [workflow]: c.inline_workflow });
      if (!stillRefused(c.key)) {
        assert.deepEqual(validate(repo, workflow, 'valid').report.diagnostics, []);
        return;
      }
      const { report } = validate(repo, workflow, 'unsupported');
      const d = findDiagnostic(report, { file: workflow, path: c.key, line: c.line, key: lastKey(c.key) }, 'unsupported');
      assertKeyOnLine(repo, d);
      // The empty-permissions case also uses actions/checkout@v4; only its own key is pinned down here.
      if (c.id !== 'single-permissions-empty') assert.equal(report.diagnostics.length, 1);
    });
  }
});

test('the combined revision 3 workflow refuses every stated key', () => {
  const c = REFUSALS_R3.cases.find((x) => x.id === 'combined-reports-every-key');
  const root = path.join(REPOS, REFUSALS.repo);
  const lines = Object.fromEntries(REFUSALS.cases.find((x) => x.id === 'ignored-keys').keys.map((k) => [k.path, k.line]));
  const { report } = validate(root, c.workflow, 'unsupported');
  for (const key of c.keys.filter(stillRefused)) {
    findDiagnostic(report, { file: c.workflow, path: key, line: lines[key], key: lastKey(key) }, 'unsupported');
  }
});

test('invalid input outranks unsupported features and every error is reported', () => {
  const workflow = '.github/workflows/ci.yml';
  const repo = makeRepo({
    [workflow]: [
      'name: Mixed',
      'on: push',
      'permissions: {}',
      'jobs:',
      '  build:',
      '    runs-on: ubuntu-latest',
      '    retry-count: 2',
      '    steps:',
      '      - run: echo build',
      '  later:',
      '    needs: absent',
      '    runs-on: ubuntu-latest',
      '    services:',
      '      db:',
      '        image: postgres:17',
      '    steps:',
      '      - run: echo later',
      '',
    ].join('\n'),
  });
  const { report } = validate(repo, workflow, 'invalid');
  findDiagnostic(report, { file: workflow, line: 7, key: 'retry-count', path: 'jobs.build.retry-count' }, 'invalid');
  findDiagnostic(report, { file: workflow, line: 11, key: 'needs', path: 'jobs.later.needs' }, 'invalid');
  findDiagnostic(report, { file: workflow, line: 3, key: 'permissions', path: 'permissions' }, 'unsupported');
  findDiagnostic(report, { file: workflow, line: 13, key: 'services', path: 'jobs.later.services' }, 'unsupported');
});

test('CRLF sources are hashed as raw bytes and located by line', () => {
  const workflow = '.github/workflows/ci.yml';
  const valid = 'name: CI\r\non: push\r\njobs:\r\n  build:\r\n    runs-on: ubuntu-latest\r\n    steps:\r\n      - run: echo crlf\r\n';
  const raw = Buffer.from(valid, 'utf8');
  const { report } = validate(makeRepo({ [workflow]: raw }), workflow, 'valid');
  assert.deepEqual(report.files, [{ file: workflow, sha256: sha256(raw), bytes: raw.length }]);
  assert.notEqual(sha256(raw), sha256(Buffer.from(valid.replaceAll('\r\n', '\n'))));

  const dup = 'name: Dup\r\non: push\r\njobs:\r\n  build:\r\n    runs-on: ubuntu-latest\r\n    runs-on: ubuntu-latest\r\n    steps:\r\n      - run: echo dup\r\n';
  const bad = validate(makeRepo({ [workflow]: dup }), workflow, 'invalid').report;
  findDiagnostic(bad, { file: workflow, line: 6, key: 'runs-on' }, 'invalid');
});

test('a dependency-only change alters only that dependency digest', () => {
  const workflow = '.github/workflows/ci.yml';
  const action = '.github/actions/hello/action.yml';
  const files = {
    [workflow]: 'name: CI\non: push\njobs:\n  build:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: ./.github/actions/hello\n',
    [action]: 'name: Hello\ndescription: First wording\nruns:\n  using: composite\n  steps:\n    - run: echo hello\n      shell: bash\n',
  };
  const first = validate(makeRepo(files), workflow, 'valid').report;
  const changed = { ...files, [action]: files[action].replace('First wording', 'Second wording') };
  const second = validate(makeRepo(changed), workflow, 'valid').report;
  const entry = (r, f) => r.files.find((x) => x.file === f);
  assert.deepEqual(entry(second, workflow), entry(first, workflow));
  assert.notEqual(entry(second, action).sha256, entry(first, action).sha256);
  assert.equal(entry(second, action).sha256, sha256(Buffer.from(changed[action])));
  assert.deepEqual({ ...second, files: [] }, { ...first, files: [] });
});

test('repository code is never executed', () => {
  const workflow = '.github/workflows/ci.yml';
  const marker = (name) => `require('node:fs').writeFileSync(require('node:path').join(__dirname, '${name}'), 'ran');\n`;
  const repo = makeRepo({
    [workflow]: 'name: CI\non: push\njobs:\n  build:\n    runs-on: ubuntu-latest\n    steps:\n      - run: touch run-marker\n      - uses: ./.github/actions/touch\n',
    '.github/actions/touch/action.yml': 'name: Touch\ndescription: Writes a marker\nruns:\n  using: node24\n  main: main.js\n  post: post.js\n',
    '.github/actions/touch/main.js': marker('main-marker'),
    '.github/actions/touch/post.js': marker('post-marker'),
  });
  const before = snapshot(repo);
  validate(repo, workflow, 'valid');
  assert.deepEqual(snapshot(repo), before);
  assert.ok(!fs.existsSync(path.join(repo, 'run-marker')));
});

test('command usage and setup errors exit 2', async (t) => {
  const repo = makeRepo({ '.github/workflows/ci.yml': 'name: CI\non: push\njobs: {}\n' });
  const cases = {
    'no arguments': [],
    'repository only': [repo],
    'missing repository': [path.join(repo, 'absent'), '.github/workflows/ci.yml'],
    'missing workflow': [repo, '.github/workflows/absent.yml'],
  };
  for (const [name, args] of Object.entries(cases)) {
    await t.test(name, () => {
      const before = snapshot(repo);
      const result = runCli(args);
      assert.equal(result.status, 2, `exit ${result.status}\nstdout: ${result.stdout}\nstderr: ${result.stderr}`);
      assert.deepEqual(snapshot(repo), before);
    });
  }
});

test('aliased values are located where the workflow uses them', () => {
  const workflow = '.github/workflows/ci.yml';
  const repo = makeRepo({
    [workflow]: 'name: AliasLoc\non: push\nenv:\n  ACT: &a ./.github/actions/absent\n  RUNNER: &r macos-latest\n  SH: &s python\n  JOB: &j missing\njobs:\n  build:\n    runs-on: *r\n    needs: *j\n    steps:\n      - uses: *a\n      - run: echo ok\n        shell: *s\n',
  });
  const { report } = validate(repo, workflow, 'invalid');
  assert.deepEqual(report.diagnostics.map((d) => `${d.kind}@${d.line}:${d.path}`), [
    'unsupported@10:jobs.build.runs-on',
    'invalid@11:jobs.build.needs',
    'invalid@13:jobs.build.steps[0].uses',
    'unsupported@15:jobs.build.steps[1].shell',
  ]);
  for (const d of report.diagnostics) assertKeyOnLine(repo, d);
});

test('an incomplete job or step gets one mapping error and keeps its unsupported keys', () => {
  const workflow = '.github/workflows/ci.yml';
  const locations = (text) => validate(makeRepo({ [workflow]: text }), workflow, 'invalid').report.diagnostics.map((d) => `${d.kind}@${d.line}:${d.path}`).sort();
  assert.deepEqual(locations('name: Bad\non: push\njobs:\n  never:\n    permissions: {}\n    if: false\n'),
    ['invalid@5:jobs.never', 'unsupported@5:jobs.never.permissions']);
  assert.deepEqual(locations('name: Bad\non: push\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - if: false\n        name: x\n'),
    ['invalid@7:jobs.test.steps[0]']);
  const action = '.github/actions/incomplete/action.yml';
  const repo = makeRepo({
    [workflow]: 'name: Uses\non: push\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: ./.github/actions/incomplete\n',
    [action]: 'name: a\ndescription: d\nruns:\n  using: composite\n  steps:\n    - if: false\n      name: x\n',
  });
  const { report } = validate(repo, workflow, 'invalid');
  assert.deepEqual(report.diagnostics.map((d) => `${d.file}:${d.kind}@${d.line}:${d.path}`), [`${action}:invalid@6:runs.steps[0]`]);
});
