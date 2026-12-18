import { z } from "zod";
import { id } from "./api";
import { wellFormed } from "./action-requirements";

const maxFile = 64 * 1024 ** 2;
const instant = z.string().refine((value) => {
  if (!/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,3})?Z$/.test(value)) return false;
  const time = Date.parse(value);
  return Number.isFinite(time) && new Date(time).toISOString().slice(0, 19) === value.slice(0, 19);
});
const entry = z
  .strictObject({
    id,
    key: z
      .string()
      .min(1)
      .refine(
        (value) => wellFormed(value) && Array.from(value).length <= 512 && !/[,\x00]/.test(value),
      ),
    scope: z
      .string()
      .regex(/^refs\/(?:(?:heads|tags)\/[^\x00]+|pull\/[1-9]\d{0,18}\/merge)$/)
      .refine((value) => wellFormed(value) && Array.from(value).length <= 255),
    version: z.string().regex(/^[a-f0-9]{64}$/),
    size: id.max(maxFile),
    finalized_at: instant,
    used_at: instant,
    protected_until: instant,
    expires_at: instant,
    protected: z.boolean(),
    expired: z.boolean(),
  })
  .refine((row) => {
    const used = Date.parse(row.used_at);
    return (
      Date.parse(row.finalized_at) <= used &&
      Date.parse(row.protected_until) - used === 10 * 60 * 1000 &&
      Date.parse(row.expires_at) - used === 7 * 86400 * 1000 &&
      !(row.expired && row.protected)
    );
  });
export type CacheEntry = z.infer<typeof entry>;

export function cachePage(before: string | null) {
  return z
    .strictObject({ items: z.array(entry).max(50), next: id.nullable() })
    .refine(({ items, next }) => {
      let previous = before === null ? Infinity : Number(before);
      for (const item of items) {
        if (item.id >= previous) return false;
        previous = item.id;
      }
      return next === null || next === items.at(-1)?.id;
    });
}

const count = z.number().int().nonnegative();
export const cacheUsage = z
  .strictObject({
    stored_count: count,
    stored_bytes: count,
    reserved_count: count,
    reserved_bytes: count,
    entry_limit_bytes: id,
    repository_limit_bytes: id.max(2 ** 40),
    repository_limit_entries: id.max(512),
    installation_limit_bytes: id.max(2 ** 42),
  })
  .refine(
    (u) =>
      // Lowering a configured budget doesn't shrink previously finalized entries.
      u.entry_limit_bytes ===
        Math.min(maxFile, u.repository_limit_bytes, u.installation_limit_bytes) &&
      u.reserved_bytes === u.reserved_count * u.entry_limit_bytes &&
      u.stored_count + u.reserved_count <= u.repository_limit_entries &&
      u.stored_bytes >= u.stored_count &&
      u.stored_bytes <= u.stored_count * maxFile,
  );
export type CacheUsage = z.infer<typeof cacheUsage>;

export function deletionReceipt(cacheId: number) {
  return z.strictObject({ id: z.literal(cacheId) });
}
