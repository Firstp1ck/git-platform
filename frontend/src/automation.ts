import { z } from "zod";
import { id, name, type Failure } from "./api";
import { checkPattern, review } from "./landing";

const label = z.string().regex(new RegExp("^" + checkPattern + "$"));
const sha = z.string().regex(/^[a-f0-9]{40}$/);
export const triggers = ["manual", "branch", "pull", "schedule", "external"] as const;
export const statuses = [
  "waiting",
  "running",
  "cancelling",
  "recovery_required",
  "success",
  "failed",
  "cancelled",
  "stale",
  "blocked",
] as const;
const trigger = z.enum(triggers);
const status = z.enum(statuses);
const output = z.object({ filename: name });
const command = z.object({
  artifact: z
    .union([
      output.extend({ space: z.string().regex(/^[0-9a-f]{32}$/), version: id }),
      output.extend({ restricted: z.literal(true) }),
      output.strict(),
    ])
    .optional(),
  name: label,
  argv: z.array(z.string()).min(1).max(32),
  seconds: id.max(60),
});
export const definition = z.object({
  branch: name,
  triggers: z.array(trigger),
  interval: z.number().int().nonnegative(),
  steps: z
    .array(z.union([command, z.object({ uses: id })]))
    .min(1)
    .max(8),
});
export const validated = z.object({ expanded: z.array(command).min(1).max(8) });
export const workflow = validated.extend({
  id,
  name: label,
  version: id,
  enabled: z.boolean(),
  author: name,
  created_at: name,
  definition,
  next_at: name.nullable(),
});
export const workflows = z.object({ items: z.array(workflow).max(32) });
export const history = z.object({ items: z.array(workflow), next: id.nullable() });
export type Workflow = z.infer<typeof workflow>;
export type Definition = z.infer<typeof definition>;
export const requirements = z.object({
  branch: name,
  version: z.number().int().nonnegative(),
  workflows: z.array(label).max(16),
});
export const runnerChecks = z.object({
  generation: id,
  revision: review.shape.revision,
  items: z.array(
    z.object({
      name: label,
      workflow_id: id,
      enabled: z.boolean(),
      run_id: id.nullable(),
      status: status.nullable(),
    }),
  ),
});
const attempt = z.object({
  id,
  workflow_id: id,
  name: label,
  version: id,
  trigger,
  actor: name,
  ref: name,
  oid: sha,
  number: id.nullable(),
  generation: id.nullable(),
  base_oid: sha.nullable(),
  retry_of: id.nullable(),
  status,
  reason: name.nullable(),
  created_at: name,
  started_at: name.nullable(),
  finished_at: name.nullable(),
});
export const runs = z.object({ items: z.array(attempt), next: id.nullable() });
export const run = attempt.extend({
  steps: z
    .array(
      z.object({
        name: label,
        status: z.enum(["waiting", "running", "success", "failed", "cancelled", "skipped"]),
        duration_ms: z.number().int().nonnegative().nullable(),
        exit_code: z.number().int().nullable(),
      }),
    )
    .max(8),
});
export const log = z.object({
  chunks: z.array(z.object({ step: label, text: z.string() })).max(8),
  truncated: z.boolean(),
  expired: z.boolean(),
});
export type Run = z.infer<typeof run>;
export type Log = z.infer<typeof log>;

export function terminal(value: Run["status"]) {
  return ["success", "failed", "cancelled", "stale", "blocked"].includes(value);
}
export function unsupported(error?: Failure) {
  return error?.status === 404 && error.code === "not_found";
}

export function visible(text: string) {
  return text.replace(
    /[\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2066-\u2069\ufeff]/g,
    (c) => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0"),
  );
}

export function logLines(chunks: Log["chunks"], step: string, find: string, context: number) {
  const rows: { step: string; line: number; text: string; match: boolean }[] = [];
  for (const chunk of chunks) {
    if ((step && chunk.step !== step) || !chunk.text) continue;
    const lines = chunk.text.split("\n");
    if (lines.at(-1) === "") lines.pop();
    let next = 0;
    for (let index = 0; index < lines.length; index++) {
      if (find && !lines[index]!.includes(find)) continue;
      next = Math.max(next, index - context);
      while (next <= index + context && next < lines.length) {
        const text = lines[next]!;
        rows.push({ step: chunk.step, line: next + 1, text, match: !!find && text.includes(find) });
        next++;
      }
    }
  }
  return rows;
}
