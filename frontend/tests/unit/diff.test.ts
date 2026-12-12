import { expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import fixtures from "../../../docs/fixtures/responses.json";
import { parsePatch } from "../../src/diff";
import { validLength } from "../../src/api";

test("Git headers are metadata and each side advances independently", () => {
  const text = readFileSync("../docs/fixtures/change.diff", "utf8");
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
