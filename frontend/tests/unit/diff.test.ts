import { expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import fixtures from "../../../wiki/fixtures/responses.json";
import { annotated, findLine, parsePatch } from "../../src/diff";
import { validLength } from "../../src/api";

test("Git headers are metadata and each side advances independently", () => {
  const text = readFileSync("../wiki/fixtures/change.diff", "utf8");
  expect(text).toBe(fixtures.patch.text);
  const { blocks } = parsePatch(text);
  expect(blocks.map((block) => [block.tone, block.old, block.next])).toEqual([
    ["meta", ["", "", ""], ["", "", ""]],
    ["hunk", [""], [""]],
    ["context", ["1"], ["1"]],
    ["removed", ["2"], [""]],
    ["added", [""], ["2"]],
    ["context", ["3"], ["3"]],
  ]);
  expect(blocks.flatMap((block) => block.lines).join("\n") + "\n").toBe(text);
});
test("metadata, no newline markers, missing counts and zero ranges", () => {
  const { blocks } = parsePatch(
    "old mode 100644\nnew mode 100755\n@@ -90 +0,0 @@\n---example\n\\ No newline at end of file\n@@ -0,0 +500 @@\n+++example",
  );
  expect(blocks[0]?.tone).toBe("meta");
  expect(blocks[2]?.old).toEqual(["90"]);
  expect(blocks[3]?.next).toEqual([""]);
  expect(blocks.at(-1)?.next).toEqual(["500"]);
});
test("limits count Unicode code points", () => {
  expect(validLength("😀".repeat(200), 200)).toBe(true);
  expect(validLength("😀".repeat(201), 200)).toBe(false);
});

test("anchors distinguish both sides, context, blank lines and no-newline markers", () => {
  const { blocks } = parsePatch(
    fixtures.patch.text + "@@ -10 +11 @@\n-\n+ dog\n\\ No newline at end of file\n",
  );
  expect(findLine(blocks, "old", "2")?.excerpt).toBe("before");
  expect(findLine(blocks, "new", "2")?.excerpt).toBe("after");
  expect(findLine(blocks, "new", "1")?.excerpt).toBe("first");
  expect(findLine(blocks, "old", "1")?.excerpt).toBe("first");
  expect(findLine(blocks, "old", "10")?.excerpt).toBe("");
  expect(findLine(blocks, "new", "11")?.excerpt).toBe(" dog");
  expect(findLine(blocks, "old", "11")).toBeUndefined();
  expect(findLine(blocks, "new", "12")).toBeUndefined();
  expect(findLine(blocks, "new", "")).toBeUndefined();
});
test("large patches split only after lines with notes", () => {
  const { blocks } = parsePatch("@@ -1,5000 +2,5000 @@\n" + " context\n".repeat(5000));
  const rows = annotated(blocks, [
    { side: "old", line: 2400 },
    { side: "new", line: 2401 },
  ]);
  expect(rows.map(({ block, notes }) => [block.lines.length, notes.length])).toEqual([
    [1, 0],
    [2400, 2],
    [2600, 0],
  ]);
});
