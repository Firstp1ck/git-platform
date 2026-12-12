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

export type Side = "old" | "new";
export type Selection = { side: Side; line: number; excerpt: string };

export function selection(block: Block, side: Side, index: number): Selection | undefined {
  const number = (side === "old" ? block.old : block.next)[index];
  if (number) return { side, line: Number(number), excerpt: block.lines[index]!.slice(1) };
}

export function findLine(blocks: Block[], side: Side, line: string) {
  if (!line) return;
  for (const block of blocks) {
    const index = (side === "old" ? block.old : block.next).indexOf(line);
    if (index >= 0) return selection(block, side, index);
  }
}

// Keep contiguous runs intact even on very large diffs. Only annotated lines
// need an extra row in the DOM.
export function annotated<T extends { side: Side; line: number }>(blocks: Block[], threads: T[]) {
  const byLine = new Map<string, T[]>();
  for (const item of threads) {
    const key = item.side + item.line;
    byLine.set(key, [...(byLine.get(key) ?? []), item]);
  }
  const rows: { block: Block; notes: T[] }[] = [];
  for (const block of blocks) {
    let start = 0;
    function append(end: number, notes: T[]) {
      rows.push({
        block:
          start === 0 && end === block.lines.length
            ? block
            : {
                tone: block.tone,
                old: block.old.slice(start, end),
                next: block.next.slice(start, end),
                lines: block.lines.slice(start, end),
              },
        notes,
      });
      start = end;
    }
    if (threads.length)
      for (let i = 0; i < block.lines.length; i++) {
        const before = byLine.get("old" + block.old[i]);
        const after = byLine.get("new" + block.next[i]);
        if (before || after) append(i + 1, [...(before ?? []), ...(after ?? [])]);
      }
    if (start < block.lines.length) append(block.lines.length, []);
  }
  return rows;
}
