import { z } from "zod";
import { id } from "./api";
import { stepPhases } from "./action-runs";

const timestamp = z
  .string()
  .regex(/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)$/)
  .refine((value) => {
    const time = Date.parse(value);
    return (
      Number.isFinite(time) && new Date(time).toISOString().slice(0, 19) === value.slice(0, 19)
    );
  });
const chunk = z.strictObject({
  seq: id,
  phase: z.enum(stepPhases),
  step_ordinal: z.number().int().nonnegative(),
  line_start: id,
  line_count: id,
  content: z
    .string()
    .min(1)
    .refine((value) => !/[\ud800-\udfff]/u.test(value)),
  truncated: z.boolean(),
});
type Chunk = z.infer<typeof chunk>;

function lineCount(content: string) {
  let count = content.endsWith("\n") ? 0 : 1;
  for (let i = content.indexOf("\n"); i >= 0; i = content.indexOf("\n", i + 1)) count++;
  return count;
}

export function jobLog(run: number, job: number) {
  return z
    .strictObject({
      run_id: z.literal(run),
      job_id: z.literal(job),
      attempt_number: id,
      published_at: timestamp,
      expires_at: timestamp.nullable(),
      truncated: z.boolean(),
      chunks: z.array(chunk),
    })
    .refine((log) => {
      let line = 1;
      for (const [index, row] of log.chunks.entries()) {
        if (
          row.seq !== index + 1 ||
          row.line_start !== line ||
          row.line_count !== lineCount(row.content)
        )
          return false;
        line += row.line_count;
      }
      return log.truncated === log.chunks.some((row) => row.truncated);
    });
}
export type JobLog = z.infer<ReturnType<typeof jobLog>>;
export type LogLine = {
  chunk: Chunk;
  number: number;
  start: number;
  end: number;
  match: number | null;
};
export const pageSize = 100;

// Keep only the possible leading context. A match consumes it, so overlapping
// ranges never repeat a line. LF belongs to the preceding line for multiline finds.
function* selected(chunk: Chunk, needle: string, context: number) {
  const { content } = chunk;
  const pending: LogLine[] = [];
  let hit = needle ? content.indexOf(needle) : -1;
  let matchEnd = 0,
    through = 0,
    number = chunk.line_start;
  for (let start = 0; start < content.length; number++) {
    const lf = content.indexOf("\n", start);
    const end = lf < 0 ? content.length : lf;
    let match = matchEnd > start ? start : null;
    if (hit !== -1 && hit <= end) {
      match = hit;
      matchEnd = hit + needle.length;
      // The first occurrence starting here reaches at least as far in lines
      // as any other starting on this line (every occurrence has the same LF count).
      hit = content.indexOf(needle, end + 1);
    }
    const line = { chunk, number, start, end, match };
    if (match !== null) {
      yield* pending;
      pending.length = 0;
      through = number + context;
    }
    if (!needle || number <= through) yield line;
    else if (hit === -1) return;
    else if (context) {
      if (pending.length === context) pending.shift();
      pending.push(line);
    }
    start = end + 1;
  }
}

export function logPage(log: JobLog, needle: string, context: number, page: number) {
  const lines: LogLine[] = [];
  let skip = pageSize * page;
  for (const chunk of log.chunks) {
    if (!needle && skip >= chunk.line_count) {
      skip -= chunk.line_count;
      continue;
    }
    for (const line of selected(chunk, needle, context)) {
      if (skip) {
        skip--;
        continue;
      }
      if (lines.length === pageSize) return { lines, more: true };
      lines.push(line);
    }
  }
  return { lines, more: false };
}

export const partSize = 1000;
// Keep surrogate pairs together even when the boundary falls inside one.
function boundary(line: LogLine, position: number) {
  const index = Math.min(line.end, Math.max(line.start, position));
  return index > line.start && /[\udc00-\udfff]/.test(line.chunk.content.charAt(index))
    ? index - 1
    : index;
}
export function logPart(line: LogLine, offset: number) {
  const start = boundary(line, offset),
    end = boundary(line, offset + partSize);
  const text = line.chunk.content.slice(start, end).replace(/[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/gu, (c) => {
    if (c === "\t") return "\\t";
    if (c === "\r") return "\\r";
    return "\\u" + c.codePointAt(0)!.toString(16).padStart(4, "0");
  });
  return { start, end, text };
}
