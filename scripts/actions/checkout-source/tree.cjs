'use strict';

const { TextDecoder } = require('node:util');

function check(condition) {
  if (!condition) throw new Error('Invalid source checkout');
}

function decode(bytes) {
  return new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes);
}

function safePath(name) {
  check(typeof name === 'string' && name.length <= 1024);
  for (const part of name.split('/')) {
    check(part && part !== '.' && part !== '..' && part.toLowerCase() !== '.git');
    check(!/[\x00-\x1f\x7f\\:]/.test(part) && part.trim() === part && !part.endsWith('.'));
  }
  return name;
}

function repository(name) {
  check(/^[\w.-]+\/[\w.-]+$/.test(safePath(name)));
  return name;
}

function bindings(input) {
  const entries = JSON.parse(input);
  check(Array.isArray(entries) && entries.length > 0 && entries.length <= 16);
  const ids = new Set();
  const names = new Set();
  const sources = new Map();
  for (const entry of entries) {
    check(Object.keys(entry).length === 2);
    const name = repository(entry.repository);
    check(Number.isSafeInteger(entry.id) && entry.id > 0);
    check(!ids.has(entry.id) && !names.has(name.toLowerCase()));
    ids.add(entry.id);
    names.add(name.toLowerCase());
    sources.set(name, entry.id);
  }
  return sources;
}

function resolveSource(parent, url) {
  const sibling = /^\.\.\/([\w.-]+)\.git$/.exec(url);
  if (sibling) return repository(parent.split('/')[0] + '/' + sibling[1]);
  const local = /^\/git\/([\w.-]+\/[\w.-]+)\.git$/.exec(url);
  check(local);
  return repository(local[1]);
}

// Parse only the declarative subset. Never give repository configuration to Git.
function modules(parent, bytes, links) {
  check(bytes.length <= 1024 ** 2);
  const sections = new Map();
  let current;
  for (const line of decode(bytes).split(/\r?\n/)) {
    if (/^[ \t]*$/.test(line)) continue;
    const header = /^[ \t]*\[submodule "([\w./-]+)"\][ \t]*$/.exec(line);
    if (header) {
      const name = safePath(header[1]);
      check(!sections.has(name));
      current = {};
      sections.set(name, current);
      continue;
    }
    const field = /^[ \t]*(path|url)[ \t]*=[ \t]*([\w./-]+)[ \t]*$/.exec(line);
    check(current && field && !Object.hasOwn(current, field[1]));
    current[field[1]] = field[2];
  }
  const children = new Map();
  for (const { path, url } of sections.values()) {
    check(links.has(safePath(path)) && !children.has(path));
    children.set(path, resolveSource(parent, url));
  }
  check(children.size === links.size);
  return children;
}

function tree(bytes, budget) {
  const records = decode(bytes).split('\0');
  check(records.pop() === '' && records.length <= budget.files);
  budget.files -= records.length;
  const files = [];
  const links = new Map();
  const seen = new Set();
  for (const record of records) {
    const match = /^(100644|100755|160000) (blob|commit) ([a-f0-9]{40}) +(-|\d+)\t(.+)$/.exec(record);
    check(match);
    const [, mode, type, oid, length, name] = match;
    safePath(name);
    check(!seen.has(name));
    seen.add(name);
    if (mode === '160000') {
      check(type === 'commit' && length === '-');
      links.set(name, oid);
    } else {
      const size = Number(length);
      check(type === 'blob' && size <= budget.bytes);
      budget.bytes -= size;
      files.push({ name, oid, size, mode: mode === '100755' ? 0o755 : 0o644 });
    }
  }
  return { files, links };
}

module.exports = { check, bindings, safePath, tree, modules };
