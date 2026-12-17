'use strict';

const { spawn } = require('node:child_process');
const { createHash } = require('node:crypto');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { bindings, check, modules, safePath, tree } = require('./tree.cjs');

const MiB = 1024 ** 2;
const deadline = performance.now() + 90_000;
const budget = { checkouts: 16, files: 4096, bytes: 64 * MiB };
const tokens = new Map();
const approvals = new Map();
const env = process.env;
const workspace = env.GITHUB_WORKSPACE;
let gateway;
let stage = 'inputs';

function remaining() {
  const ms = Math.floor(deadline - performance.now());
  check(ms > 0);
  return ms;
}

function request(url, token, method, limit, body) {
  const headers = { Authorization: 'Bearer ' + token };
  if (body) {
    headers.Accept = headers['Content-Type'] = 'application/vnd.git-lfs+json';
    headers['Content-Length'] = Buffer.byteLength(body);
  }
  const timeout = remaining();
  return new Promise((resolve, reject) => {
    const req = http.request(url, { method, headers, agent: false }, (res) => {
      const size = Number(res.headers['content-length']);
      res.on('error', reject);
      if (res.statusCode !== 200 || !Number.isSafeInteger(size) || size < 0 || size > limit) {
        req.destroy(new Error('Source request refused'));
        return;
      }
      const chunks = [];
      let count = 0;
      res.on('data', (chunk) => {
        count += chunk.length;
        if (count > size) req.destroy(new Error('Excess response'));
        else chunks.push(chunk);
      });
      res.on('end', () => {
        if (count === size && res.complete) resolve(Buffer.concat(chunks, count));
        else reject(new Error('Incomplete response'));
      });
    });
    const timer = setTimeout(() => req.destroy(new Error('Deadline')), timeout);
    req.on('close', () => clearTimeout(timer));
    req.on('error', reject);
    req.end(body);
  });
}

async function grant(id, commit) {
  stage = 'source approval';
  const url = gateway + '/' + id + '/' + commit + '/grant';
  const reply = JSON.parse(await request(url, env.GITHUB_TOKEN, 'POST', 16384));
  const { token, approval_id: approval } = reply;
  check(reply.source_repo === id && reply.source_commit === commit);
  check(Number.isSafeInteger(approval) && approval > 0);
  check(typeof token === 'string' && /^gpsrc1_[a-f0-9]{96}$/.test(token));
  // Repeated gitlinks can receive the same grant within one expiry second.
  const pin = id + '/' + commit;
  check(!approvals.has(approval) || approvals.get(approval) === pin);
  check(token !== env.GITHUB_TOKEN && (!tokens.has(token) || tokens.get(token) === approval));
  approvals.set(approval, pin);
  tokens.set(token, approval);
  return { token, remote: gateway + '/' + approval + '/snapshot.git' };
}

async function hydrate(source, bytes) {
  const prefix = bytes.subarray(0, 256).toString('latin1');
  if (!/^\s*version\s+https?:\/\/(git-lfs\.github\.com|hawser\.github\.com)/i.test(prefix)
      && !/^(?:version [^\n]*\n)?oid sha256:/i.test(prefix)) return bytes;
  stage = 'LFS pointer';
  check(bytes.length < 1024);
  const match = /^version https:\/\/git-lfs\.github\.com\/spec\/v1\noid sha256:([a-f0-9]{64})\nsize (0|[1-9]\d*)\n$/.exec(bytes.toString('latin1'));
  check(match);
  const oid = match[1];
  const size = Number(match[2]);
  check(size <= 32 * MiB && size <= budget.bytes);
  budget.bytes -= size;
  const base = source.remote + '/info/lfs/objects/';
  const body = JSON.stringify({ operation: 'download', transfers: ['basic'], objects: [{ oid, size }] });
  stage = 'LFS batch';
  const batch = JSON.parse(await request(base + 'batch', source.token, 'POST', 65536, body));
  check(batch.transfer === 'basic' && Array.isArray(batch.objects) && batch.objects.length === 1);
  const [object] = batch.objects;
  check(!object.error && object.oid === oid && object.size === size);
  check(object.actions.download.href === base + oid);
  stage = 'LFS download';
  const data = await request(base + oid, source.token, 'GET', size);
  check(data.length === size && createHash('sha256').update(data).digest('hex') === oid);
  return data;
}

function git(cwd, args, { source, input, limit = 4096 } = {}) {
  const childEnv = {
    PATH: '/usr/bin', GIT_EXEC_PATH: '/usr/lib/git-core', TMPDIR: cwd,
    GIT_CONFIG_NOSYSTEM: '1', GIT_CONFIG_GLOBAL: '/dev/null',
    GIT_TERMINAL_PROMPT: '0', GIT_ALLOW_PROTOCOL: 'http',
  };
  if (source) {
    childEnv.GIT_CONFIG_COUNT = '1';
    childEnv.GIT_CONFIG_KEY_0 = 'http.' + source.remote + '/.extraHeader';
    childEnv.GIT_CONFIG_VALUE_0 = 'Authorization: Bearer ' + source.token;
  }
  const flags = ['-c', 'credential.helper=', '-c', 'http.followRedirects=false',
    '-c', 'core.hooksPath=/dev/null', '-c', 'push.default=nothing', '-c', 'gc.auto=0'];
  const timeout = remaining();
  return new Promise((resolve, reject) => {
    const child = spawn('/usr/bin/git', [...flags, ...args], {
      cwd, env: childEnv, detached: true, stdio: ['pipe', 'pipe', 'ignore'],
    });
    let failed = false;
    const chunks = [];
    let size = 0;
    function stop() {
      failed = true;
      // Include the HTTP helper even if Git itself has already exited.
      if (child.pid) {
        try { process.kill(-child.pid, 'SIGKILL'); }
        catch (error) { if (error.code !== 'ESRCH') reject(error); }
      }
    }
    const timer = setTimeout(stop, timeout);
    child.on('error', reject);
    child.stdin.on('error', stop);
    child.stdout.on('error', stop);
    child.stdout.on('data', (chunk) => {
      size += chunk.length;
      if (size > limit) stop();
      else chunks.push(chunk);
    });
    child.on('close', (code) => {
      clearTimeout(timer);
      if (failed || code !== 0) reject(new Error('Git failed'));
      else resolve(Buffer.concat(chunks, size));
    });
    child.stdin.end(input);
  });
}

async function snapshot(source, commit) {
  stage = 'snapshot fetch';
  const tmp = fs.mkdtempSync(path.join(workspace, '.source-'));
  try {
    await git(tmp, ['clone', '--bare', '--template=', '--single-branch', '--no-tags',
      '--depth=1', '--branch=snapshot', '--', source.remote, '.'], { source });
    stage = 'snapshot verification';
    const head = await git(tmp, ['rev-parse', '--verify', 'HEAD^{commit}']);
    check(head.toString() === commit + '\n');
    const listing = await git(tmp, ['ls-tree', '-rlz', 'HEAD'], { limit: 5 * MiB });
    const { files, links } = tree(listing, budget);
    const input = files.map(file => file.oid + '\n').join('');
    const limit = files.reduce((total, file) => total + file.size + 64, 0);
    const blobs = await git(tmp, ['cat-file', '--batch'], { input, limit });
    let offset = 0;
    for (const file of files) {
      const header = Buffer.from(file.oid + ' blob ' + file.size + '\n');
      check(blobs.subarray(offset, offset + header.length).equals(header));
      offset += header.length;
      file.bytes = blobs.subarray(offset, offset + file.size);
      offset += file.size;
      check(blobs[offset++] === 10);
    }
    check(offset === blobs.length);
    return { files, links };
  } finally {
    fs.rmSync(tmp, { recursive: true });
  }
}

async function checkout(sources, name, commit, dir, ancestors) {
  stage = 'source mapping';
  check(sources.has(name) && ancestors.length <= 3 && !ancestors.includes(name));
  check(budget.checkouts > 0 && /^[0-9a-f]{40}$/.test(commit));
  budget.checkouts--;
  const source = await grant(sources.get(name), commit);
  const { files, links } = await snapshot(source, commit);
  stage = 'submodule declarations';
  const children = env.INPUT_SUBMODULES === 'recursive'
    ? modules(name, files.find(file => file.name === '.gitmodules')?.bytes ?? Buffer.alloc(0), links)
    : new Map();
  for (const file of files) {
    remaining();
    const data = env.INPUT_LFS === 'true' ? await hydrate(source, file.bytes) : file.bytes;
    stage = 'file creation';
    const target = path.join(dir, file.name);
    fs.mkdirSync(path.dirname(target), { recursive: true });
    fs.writeFileSync(target, data, { mode: file.mode, flag: 'wx' });
  }
  for (const [relative, child] of children) {
    const target = path.join(dir, relative);
    fs.mkdirSync(path.dirname(target), { recursive: true });
    fs.mkdirSync(target);
    await checkout(sources, child, links.get(relative), target, [...ancestors, name]);
  }
}

async function main() {
  check(workspace !== '/' && fs.realpathSync(workspace) === workspace);
  check(/^http:\/\/127\.0\.0\.1:[1-9]\d{0,4}\/_actions\/api\/v3$/.test(env.GITHUB_API_URL));
  gateway = new URL(env.GITHUB_API_URL).origin + '/_actions/sources';
  check(env.GITHUB_TOKEN && ['false', 'recursive'].includes(env.INPUT_SUBMODULES ?? 'false'));
  check(['false', 'true'].includes(env.INPUT_LFS ?? 'false'));
  const sources = bindings(env.INPUT_SOURCES);
  check(!safePath(env.INPUT_PATH).includes('/'));
  const dir = path.join(workspace, env.INPUT_PATH);
  fs.mkdirSync(dir, { mode: 0o700 });
  try {
    await checkout(sources, env.INPUT_REPOSITORY, env.INPUT_COMMIT, dir, []);
    remaining();
  } catch (error) {
    fs.rmSync(dir, { recursive: true });
    throw error;
  }
}

main().catch(() => {
  console.error('Source checkout failed during ' + stage + '.');
  process.exitCode = 1;
});
