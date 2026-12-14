// Strict pre-parse guard for one workflow or action document.
//
// The pinned GitHub parser expands aliases without any budget and crashes on
// non-string keys, so every structural check here runs on the yaml AST before
// the document reaches it. Nothing in this module evaluates document content.
import { LineCounter, isAlias, isMap, isPair, isScalar, isSeq, parseAllDocuments } from "yaml";

/** Per-document limits from the plan's offline workflow validation section. */
export const LIMITS = Object.freeze({
  bytes: 256 * 1024,
  depth: 64,
  sourceNodes: 10_000,
  aliases: 128,
  expandedNodes: 20_000,
  expandedScalarBytes: 2 * 1024 * 1024,
});

// Explicit core-schema tags are valid YAML 1.2 that the GitHub schema does
// not need; every other tag is unknown and rejected as invalid.
const CORE_TAGS = new Set(["tag:yaml.org,2002:str", "tag:yaml.org,2002:int", "tag:yaml.org,2002:float",
  "tag:yaml.org,2002:bool", "tag:yaml.org,2002:null", "tag:yaml.org,2002:map", "tag:yaml.org,2002:seq"]);
const SAFE_SEGMENT = /^[A-Za-z0-9_][A-Za-z0-9_-]*$/;
const MAX_SEGMENT = 64;

/** Render one mapping name for a logical path or key field without raw control characters. */
export function segmentName(name) {
  if (SAFE_SEGMENT.test(name) && name.length <= MAX_SEGMENT) return name;
  const shown = name.length > MAX_SEGMENT ? `${name.slice(0, MAX_SEGMENT)}…` : name;
  return JSON.stringify(shown);
}

export function joinPath(path, name) {
  const seg = segmentName(name);
  return path === "$" ? seg : `${path}.${seg}`;
}

/** Logical path of the enclosing collection. */
export function parentPath(path) {
  const parent = path.replace(/(\.("(?:[^"\\]|\\.)*"|[^.[\]"]+)|\[\d+\])$/, "");
  return parent === path || parent === "" ? "$" : parent;
}

/** Last mapping name of a logical path, or "$" for the document root. */
export function keyOfPath(path) {
  const stripped = path.replace(/(\[\d+\])+$/, "");
  if (stripped === "$" || stripped === "") return "$";
  const m = /(?:^|\.)("(?:[^"\\]|\\.)*"|[^.[\]"]+)(?:\[\d+\])*$/.exec(stripped);
  return m ? m[1] : "$";
}

function firstInvalidUtf8(bytes) {
  const decoder = () => new TextDecoder("utf-8", { fatal: true });
  let lo = 0;
  let hi = bytes.length;
  // Smallest prefix that fails streaming decode; stream mode tolerates a
  // trailing partial character, so only a genuinely bad byte fails.
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    try {
      decoder().decode(bytes.subarray(0, mid + 1), { stream: true });
      lo = mid + 1;
    } catch {
      hi = mid;
    }
  }
  const failing = Math.min(lo, bytes.length - 1);
  // Report the start of the bad sequence: the last character boundary at
  // or before the failing byte. A sequence starts at most three bytes
  // earlier, and offset zero is always a boundary.
  for (let start = failing; start >= Math.max(0, failing - 3); start--) {
    try {
      decoder().decode(bytes.subarray(0, start));
      return start;
    } catch {
      // not a boundary yet
    }
  }
  return failing;
}

function byteLocation(bytes, offset) {
  let line = 1;
  let lineStart = 0;
  for (let i = 0; i < offset; i++) {
    if (bytes[i] === 0x0a) {
      line++;
      lineStart = i + 1;
    }
  }
  return { line, column: offset - lineStart + 1 };
}

/**
 * Decode and structurally check one document.
 *
 * Returns { text, parserText, doc, lineCounter, index, diagnostics, safe }.
 * text preserves the decoded source. parserText is available only on safe
 * documents and keeps the original positions for the parser. Diagnostics
 * are partial (no file field) with line, column, path, kind, code, reason
 * and capability. safe is true when the AST can be walked with alias
 * resolution (no syntax error, unresolved alias, cycle or exceeded limit);
 * The GitHub parser may run only when safe is true and no diagnostic is
 * invalid.
 */
export function guardDocument(bytes) {
  const diagnostics = [];
  const result = { text: undefined, parserText: undefined, doc: undefined, lineCounter: undefined, index: [], diagnostics, safe: false };
  const add = (loc, kind, code, reason, capability, path = "$") =>
    diagnostics.push({ line: loc.line, column: loc.column, path, kind, code, reason, capability });

  if (bytes.length > LIMITS.bytes) {
    add({ line: 1, column: 1 }, "invalid", "file-too-large", `document exceeds ${LIMITS.bytes} bytes`, "limits.document-bytes");
    return result;
  }
  const nul = bytes.indexOf(0);
  if (nul !== -1) {
    add(byteLocation(bytes, nul), "invalid", "nul-byte", "document contains a NUL byte", "yaml.encoding");
    return result;
  }
  try {
    result.text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  } catch {
    add(byteLocation(bytes, firstInvalidUtf8(bytes)), "invalid", "invalid-utf8", "document is not valid UTF-8", "yaml.encoding");
    return result;
  }

  const lineCounter = new LineCounter();
  result.lineCounter = lineCounter;
  const docs = parseAllDocuments(result.text, {
    version: "1.2", schema: "core", merge: false, uniqueKeys: false, strict: true, prettyErrors: false, lineCounter,
  });
  const loc = (offset) => {
    const p = lineCounter.linePos(offset ?? 0);
    return { line: p.line, column: p.col };
  };
  if (docs.length === 0) {
    add({ line: 1, column: 1 }, "invalid", "empty-document", "document contains no YAML content", "yaml.document");
    return result;
  }
  if (docs.length > 1) {
    add(loc(docs[1].range?.[0]), "invalid", "multiple-documents", "file must contain exactly one YAML document", "yaml.document");
    return result;
  }
  const doc = docs[0];
  result.doc = doc;
  if (doc.directives?.yaml?.explicit && doc.directives.yaml.version !== "1.2") {
    add({ line: 1, column: 1 }, "invalid", "yaml-version", "only YAML 1.2 documents are accepted", "yaml.version");
    return result;
  }
  let syntax = false;
  for (const e of [...doc.errors, ...doc.warnings]) {
    if (e.code === "TAG_RESOLVE_FAILED") continue;
    syntax = true;
    add(loc(e.pos?.[0]), "invalid", "yaml-syntax", `YAML syntax error (${e.code})`, "yaml.syntax");
  }
  if (doc.contents === null || (isScalar(doc.contents) && doc.contents.value === null)) {
    if (!syntax) add({ line: 1, column: 1 }, "invalid", "empty-document", "document contains no YAML content", "yaml.document");
    return result;
  }

  // Source walk: count nodes and aliases, record the location index, and
  // check keys, tags and nesting without following aliases.
  const index = result.index;
  const aliases = [];
  let sourceNodes = 0;
  let limitHit = false;
  const checkTag = (node, path) => {
    if (node.tag === undefined || isAlias(node)) return;
    const core = CORE_TAGS.has(node.tag);
    add(loc(node.range?.[0]), core ? "unsupported" : "invalid", core ? "yaml-core-tag" : "yaml-tag",
      core ? "explicit YAML tags are outside the local profile" : "unknown or unsafe YAML tag", "yaml.tags", path);
  };
  const tick = (node, path) => {
    sourceNodes++;
    if (sourceNodes <= LIMITS.sourceNodes) return true;
    limitHit = true;
    add(loc(node.range?.[0]), "invalid", "source-node-limit", `document has more than ${LIMITS.sourceNodes} YAML nodes`, "limits.source-nodes", path);
    return false;
  };
  const visit = (node, path, depth) => {
    if (limitHit || node == null || !tick(node, path)) return;
    if (node.range) index.push({ start: node.range[0], end: node.range[1], path, isKey: false });
    checkTag(node, path);
    if (isAlias(node)) {
      aliases.push({ node, path });
      return;
    }
    if (isMap(node) || isSeq(node)) {
      if (depth > LIMITS.depth) {
        limitHit = true;
        add(loc(node.range?.[0]), "invalid", "depth-limit", `nesting exceeds ${LIMITS.depth} levels`, "limits.depth", path);
        return;
      }
    }
    if (isSeq(node)) {
      node.items.forEach((item, i) => visit(item, `${path}[${i}]`, depth + 1));
    } else if (isMap(node)) {
      const seen = new Map();
      for (const pair of node.items) {
        if (limitHit) return;
        if (!isPair(pair)) continue;
        const k = pair.key;
        let childPath;
        if (isScalar(k) && typeof k.value === "string" && k.value !== "") {
          childPath = joinPath(path, k.value);
          if (!tick(k, childPath)) return;
          checkTag(k, childPath);
          if (k.range) index.push({ start: k.range[0], end: k.range[1], path: childPath, isKey: true });
          const folded = k.value.toUpperCase();
          if (seen.has(folded)) {
            add(loc(k.range?.[0]), "invalid", "duplicate-key", "key is already defined in this mapping (keys compare case-insensitively)", "yaml.unique-keys", childPath);
          } else seen.set(folded, true);
          if (k.value === "<<" && k.type === "PLAIN") {
            add(loc(k.range?.[0]), "invalid", "merge-key", "YAML merge keys are not part of YAML 1.2 or the workflow schema", "yaml.merge-keys", childPath);
          }
        } else {
          const what = isScalar(k) && k.value === "" ? "empty-key" : "non-string-key";
          childPath = joinPath(path, what === "empty-key" ? "" : "<non-string key>");
          add(loc(k?.range?.[0] ?? pair.value?.range?.[0] ?? node.range?.[0]), "invalid", what,
            what === "empty-key" ? "mapping keys must not be empty" : "mapping keys must be plain strings", "yaml.keys", childPath);
          if (k == null) continue;
          // Complex and alias keys are still walked so their aliases are
          // registered and counted before any expansion.
          if (isScalar(k)) {
            if (!tick(k, childPath)) return;
            checkTag(k, childPath);
          } else visit(k, childPath, depth + 1);
        }
        visit(pair.value, childPath, depth + 1);
      }
    }
  };
  visit(doc.contents, "$", 1);
  if (syntax || limitHit) return result;

  if (aliases.length > LIMITS.aliases) {
    const a = aliases[LIMITS.aliases];
    add(loc(a.node.range?.[0]), "invalid", "alias-limit", `document uses more than ${LIMITS.aliases} aliases`, "limits.aliases", a.path);
    return result;
  }
  const targets = new Map();
  let unresolved = false;
  for (const { node, path } of aliases) {
    const target = node.resolve(doc);
    if (!target) {
      unresolved = true;
      add(loc(node.range?.[0]), "invalid", "undefined-alias", "alias refers to no earlier anchor", "yaml.aliases", path);
    } else targets.set(node, { target, path });
  }
  if (unresolved) return result;

  // Expanded walk with memoised totals; a node met again while still open
  // is an alias cycle. Scalar text, keys included, is measured in UTF-8
  // bytes because UTF-16 length undercounts non-ASCII text up to threefold.
  const memo = new Map();
  const open = new Set();
  let cycle = false;
  const expand = (node) => {
    if (node == null || cycle) return { nodes: 0, bytes: 0, depth: 0 };
    if (isAlias(node)) {
      const { target, path } = targets.get(node);
      if (open.has(target)) {
        cycle = true;
        add(loc(node.range?.[0]), "invalid", "alias-cycle", "alias refers to a collection that contains it", "yaml.aliases", path);
        return { nodes: 0, bytes: 0, depth: 0 };
      }
      return expand(target);
    }
    if (memo.has(node)) return memo.get(node);
    open.add(node);
    let total = { nodes: 1, bytes: 0, depth: 0 };
    const addChild = (c) => {
      total.nodes += c.nodes;
      total.bytes += c.bytes;
      total.depth = Math.max(total.depth, c.depth);
    };
    if (isScalar(node)) total.bytes = Buffer.byteLength(typeof node.value === "string" ? node.value : String(node.source ?? ""), "utf8");
    else if (isSeq(node)) for (const item of node.items) addChild(expand(item));
    else if (isMap(node)) for (const pair of node.items) {
      addChild(expand(pair.key));
      addChild(expand(pair.value));
    }
    if (isMap(node) || isSeq(node)) total.depth += 1;
    open.delete(node);
    memo.set(node, total);
    return total;
  };
  const total = expand(doc.contents);
  if (cycle) return result;
  if (total.depth > LIMITS.depth) {
    add({ line: 1, column: 1 }, "invalid", "depth-limit", `nesting after alias expansion exceeds ${LIMITS.depth} levels`, "limits.depth");
    return result;
  }
  if (total.nodes > LIMITS.expandedNodes) {
    add({ line: 1, column: 1 }, "invalid", "expanded-node-limit", `alias expansion produces more than ${LIMITS.expandedNodes} nodes`, "limits.expanded-nodes");
    return result;
  }
  if (total.bytes > LIMITS.expandedScalarBytes) {
    add({ line: 1, column: 1 }, "invalid", "expanded-scalar-limit", `alias expansion produces more than ${LIMITS.expandedScalarBytes} bytes of UTF-8 scalar text`, "limits.expanded-scalars");
    return result;
  }
  result.parserText = parserText(result.text, targets);
  result.safe = true;
  return result;
}

// The GitHub reader attributes an alias's schema errors to its anchor.
// Null and empty string literals fit in every alias token. Spell them out
// only for that reader, keeping the original line offsets, AST and bytes.
function parserText(text, targets) {
  const parts = [];
  let offset = 0;
  for (const [alias, { target }] of targets) {
    if (!isScalar(target) || (target.value !== null && target.value !== "")) continue;
    const [start, end] = alias.range;
    const literal = target.value === null ? "~" : "''";
    parts.push(text.slice(offset, start), literal.padEnd(end - start));
    offset = end;
  }
  if (!parts.length) return text;
  parts.push(text.slice(offset));
  return parts.join("");
}

/** Resolve an alias node to its anchored node; other nodes return unchanged. */
export function deref(doc, node) {
  return isAlias(node) ? node.resolve(doc) : node;
}

/**
 * Map a 1-based line and column to the narrowest recorded logical path.
 * Returns { path, isKey }; prefers key entries so a key-located error
 * names that key.
 */
export function locate(guard, line, column) {
  if (!guard.lineCounter || !line) return { path: "$", isKey: false };
  const starts = guard.lineCounter.lineStarts;
  const offset = (starts[line - 1] ?? 0) + Math.max(0, (column ?? 1) - 1);
  let best;
  for (const e of guard.index) {
    if (offset < e.start || offset > e.end) continue;
    const span = e.end - e.start;
    if (!best || span < best.span || (span === best.span && e.isKey && !best.isKey)) best = { ...e, span };
  }
  return best ? { path: best.path, isKey: best.isKey } : { path: "$", isKey: false };
}
