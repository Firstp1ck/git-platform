import { z } from "zod";
import { id } from "./api";

// These schemas mirror the read checks in cli/gp_actions.py so both clients
// refuse the same malformed policy records instead of showing partial data.
const sha1 = z.string().regex(/^[0-9a-f]{40}$/);
const sha256 = z.string().regex(/^[0-9a-f]{64}$/);
const objectId = z.string().regex(/^[0-9a-f]{40}(?:[0-9a-f]{24})?$/);
const count = z.number().int().nonnegative().max(Number.MAX_SAFE_INTEGER);
const text = (limit: number) =>
  z
    .string()
    .max(limit)
    .refine((value) => !!value.trim() && !value.includes("\0"));
const unique = (limit: number, size: number) =>
  z
    .array(text(size))
    .max(limit)
    .refine((values) => new Set(values).size === values.length);
const mapping = <T extends z.ZodType>(value: T) =>
  z.record(text(64), value).refine((record) => Object.keys(record).length <= 64);
export const workflowPath = z
  .string()
  .max(255)
  .regex(/^\.github\/workflows\/[^/\\$@\0]+\.(?:yml|yaml)$/);

const policyFile = z.object({
  file: text(255),
  sha256,
  bytes: count,
  tree_oid: sha1.optional(),
  tree_sha256: sha256.optional(),
  content_tree_sha256: sha256.optional(),
});
export type PolicyFile = z.infer<typeof policyFile>;

const pinFields = {
  call_path: text(255),
  requested_ref: text(255),
  resolved_ref: text(255),
};
const pin = z.discriminatedUnion("kind", [
  z
    .object({
      ...pinFields,
      kind: z.literal("remote_action"),
      source_authority: z.literal("reviewed_pin"),
      resolved_ref: objectId,
      content_sha256: z.union([z.literal(""), sha256]),
    })
    .refine((p) => p.call_path === "remote:" + p.requested_ref),
  z
    .object({
      ...pinFields,
      kind: z.enum(["local_action", "local_workflow"]),
      source_authority: z.literal("repository"),
      content_sha256: sha256,
    })
    .refine((p) => p.requested_ref === "./" + p.resolved_ref && p.call_path === p.resolved_ref),
]);
export type Pin = z.infer<typeof pin>;

export const policySummary = z.object({
  id,
  path: workflowPath,
  version: id,
  enabled: z.boolean(),
  // The server always reports false. Approval alone never implies that a run can start.
  executable: z.literal(false),
  author: z.string().regex(/^[a-z0-9][a-z0-9_-]{0,63}$/),
  created_at: z.string().regex(/^[0-9-]+T[0-9:.]+(?:Z|\+00:00)$/),
  source_commit: sha1,
  root_sha256: sha256,
  graph_sha256: sha256,
  approval_fingerprint: sha256,
  triggers: unique(64, 64),
  runner_pools: unique(64, 255),
  max_permissions: mapping(text(16)),
  limits: mapping(count),
  engine_revision: text(64),
  files: z
    .array(policyFile)
    .min(1)
    .max(256)
    .refine((files) => new Set(files.map((f) => f.file)).size === files.length),
});
export type PolicySummary = z.infer<typeof policySummary>;

// SQLite orders the UTF-8 bytes. JavaScript's string comparison orders UTF-16
// units, which puts some supplementary characters before earlier code points.
function strictlyOrdered(keys: string[]) {
  const encoder = new TextEncoder();
  let previous: Uint8Array | undefined;
  for (const key of keys) {
    const current = encoder.encode(key);
    if (previous) {
      let i = 0;
      while (i < previous.length && previous[i] === current[i]) i++;
      if (i === current.length || (i < previous.length && previous[i]! > current[i]!)) return false;
    }
    previous = current;
  }
  return true;
}

export const policy = policySummary.extend({
  pins: z
    .array(pin)
    .max(256)
    .refine((pins) => strictlyOrdered(pins.map((p) => p.call_path + "\0" + p.requested_ref))),
});
export type Policy = z.infer<typeof policy>;

export const policies = z
  .object({ items: z.array(policySummary).max(1000) })
  .refine(({ items }) => {
    const paths = items.map((p) => p.path);
    return strictlyOrdered(paths) && new Set(items.map((p) => p.id)).size === items.length;
  });

export const historyPage = z.object({
  items: z.array(policy).max(50),
  next: id.nullable(),
});
export type HistoryPage = z.infer<typeof historyPage>;

/**
 * Checks one history page against the request that produced it.
 *
 * The server pages a single workflow path newest first by policy ID. A page must
 * stay below the requested cursor, keep one path with falling IDs and versions,
 * and offer a next cursor only as the last ID of a non-empty page.
 */
export function consistentHistory(page: HistoryPage, before: number | null, path: string) {
  let last = before;
  for (const [index, row] of page.items.entries()) {
    if (row.path !== path || (last !== null && row.id >= last)) return false;
    const previous = page.items[index - 1];
    if (previous && previous.version <= row.version) return false;
    last = row.id;
  }
  return page.next === null || (page.items.length > 0 && page.next === last);
}

export function shortSha(value: string) {
  return value.slice(0, 12);
}
