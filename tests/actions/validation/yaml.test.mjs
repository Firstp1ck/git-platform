import assert from "node:assert/strict";
import test from "node:test";
import { LIMITS, guardDocument } from "./yaml.mjs";

const LIMIT = LIMITS.expandedScalarBytes;
const utf8 = (s) => Buffer.byteLength(s, "utf8");
const guard = (text) => guardDocument(Buffer.from(text, "utf8"));
const codes = (g) => g.diagnostics.map((d) => d.code);
const located = (g) => g.diagnostics.map((d) => `${d.code}@${d.line}:${d.column}`);
const aliases = (name, n) => Array.from({ length: n }, () => `*${name}`).join(", ");

// One anchored scalar and `copies - 1` aliases to it, padded with an ASCII
// value so the expanded scalar text, keys S, L and P included, totals
// exactly `total` UTF-8 bytes.
function single(unit, copies, total) {
  const pad = total - 3 - copies * utf8(unit);
  assert.ok(pad > 0, "pad must stay a non-empty scalar");
  return `S: &s ${unit}\nL: [${aliases("s", copies - 1)}]\nP: ${"p".repeat(pad)}\n`;
}

test("expanded scalar limit counts UTF-8 bytes at the exact boundary", () => {
  for (const [unit, copies] of [["y".repeat(20_000), 104], ["é".repeat(20_000), 52], ["中".repeat(13_000), 53]]) {
    const at = guard(single(unit, copies, LIMIT));
    assert.deepEqual(codes(at), [], `${unit[0]} at the limit`);
    assert.equal(at.safe, true);
    const over = guard(single(unit, copies, LIMIT + 1));
    assert.deepEqual(located(over), ["expanded-scalar-limit@1:1"], `${unit[0]} one byte over`);
    assert.equal(over.safe, false);
    assert.equal(over.diagnostics[0].reason, `alias expansion produces more than ${LIMIT} bytes of UTF-8 scalar text`);
  }
});

test("non-ASCII alias expansion beyond 2 MiB of UTF-8 is rejected", () => {
  // Both pass a UTF-16 length check: 845,000 and 1,220,000 code units.
  const zh = `S: &s ${"中".repeat(13_000)}\nL: [${aliases("s", 65)}]\n`;
  const e = `S: &s ${"é".repeat(20_000)}\nL: [${aliases("s", 60)}]\n`;
  assert.deepEqual(codes(guard(zh)), ["expanded-scalar-limit"]);
  assert.deepEqual(codes(guard(e)), ["expanded-scalar-limit"]);
});

test("combined anchors count nested aliases and mapping keys in UTF-8 bytes", () => {
  const a = "é".repeat(3_000);
  const b = "中".repeat(2_000);
  const key = "ü".repeat(2_000);
  const copies = 127;
  // Keys A, B, C, L, P; the two anchored scalars; every copy of C holds its
  // long key, both aliases and the key V. Without the keys this stays
  // about 500 KB under the limit.
  const fixed = 5 + utf8(a) + utf8(b) + copies * (utf8(key) + utf8(a) + 1 + utf8(b));
  const doc = (total) => `A: &a ${a}\nB: &b ${b}\nC: &c {${key}: *a, V: *b}\nL: [${aliases("c", copies - 1)}]\nP: ${"p".repeat(total - fixed)}\n`;
  assert.deepEqual(codes(guard(doc(LIMIT))), []);
  assert.deepEqual(codes(guard(doc(LIMIT + 1))), ["expanded-scalar-limit"]);
});

test("invalid UTF-8 points to the start of the bad sequence", () => {
  const at = (...parts) => located(guardDocument(Buffer.concat(parts.map((p) => Buffer.from(p)))));
  assert.deepEqual(at([0xc3, 0x28], "\n"), ["invalid-utf8@1:1"]);
  assert.deepEqual(at([0xf0, 0x9f, 0x98]), ["invalid-utf8@1:1"]);
  assert.deepEqual(at([0xf0, 0x9f, 0x98, 0x28], "\n"), ["invalid-utf8@1:1"]);
  assert.deepEqual(at([0xff], "\n"), ["invalid-utf8@1:1"]);
  assert.deepEqual(at("a: ", [0xe2, 0x82, 0x28], "\n"), ["invalid-utf8@1:4"]);
  assert.deepEqual(at("a: b\nc: é", [0xf0, 0x9f, 0x98, 0x28], "\n"), ["invalid-utf8@2:6"]);
  assert.deepEqual(at("a: b\n", [0xe2, 0x82]), ["invalid-utf8@2:1"]);
});

test("deep nesting within the raw size limit is a located invalid result", () => {
  const n = LIMITS.bytes;
  const docs = {
    open: "[".repeat(n),
    closed: `${"[".repeat(n / 2 - 1)}1${"]".repeat(n / 2 - 1)}\n`,
    block: Array.from({ length: 700 }, (_, i) => `${" ".repeat(i)}k:`).join("\n"),
  };
  for (const [name, text] of Object.entries(docs)) {
    assert.ok(utf8(text) <= n, name);
    const g = guard(text);
    assert.equal(g.safe, false, name);
    assert.ok(g.diagnostics.length > 0, name);
    for (const d of g.diagnostics) {
      assert.equal(d.kind, "invalid", name);
      assert.ok(d.line >= 1 && d.column >= 1, name);
    }
  }
});
