type Tone = "context" | "added" | "removed" | "meta" | "hunk";
type Block = { tone: Tone; old: string[]; next: string[]; lines: string[] };

export function parsePatch(text: string) {
  const blocks: Block[] = [];
  let old = 0,
    next = 0,
    inHunk = false,
    digits = 2;
  for (const line of text.replace(/\n$/, "").split("\n")) {
    const range = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
    let tone: Tone = "meta",
      before = "",
      after = "";
    if (range) {
      old = Number(range[1]);
      next = Number(range[2]);
      inHunk = true;
      tone = "hunk";
    } else if (inHunk) {
      if (line.startsWith(" ")) {
        tone = "context";
        before = String(old++);
        after = String(next++);
      } else if (line.startsWith("-")) {
        tone = "removed";
        before = String(old++);
      } else if (line.startsWith("+")) {
        tone = "added";
        after = String(next++);
      } else if (line.startsWith("diff --git ")) inHunk = false;
    }
    digits = Math.max(digits, before.length, after.length);
    let block = blocks.at(-1);
    if (!block || block.tone !== tone) {
      block = { tone, old: [], next: [], lines: [] };
      blocks.push(block);
    }
    block.old.push(before);
    block.next.push(after);
    block.lines.push(line);
  }
  return { blocks, digits };
}
