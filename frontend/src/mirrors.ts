import { z } from "zod";
import { id, name } from "./api";
import { checkPattern } from "./landing";
import { modes } from "./spaces";

const reserved = /\/git\/spaces\/\d+\/[0-9a-f]{32}(?:\.git)?(?:\/|$)/i;
const label = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
export function mirrorURL(url: string, custom: boolean) {
  const parts = /^https:\/\/([a-z0-9.-]{1,253})(\/[A-Za-z0-9._/-]{1,255})$/.exec(url);
  if (!parts) return false;
  const host = parts[1]!;
  const path = parts[2]!;
  return (
    (!custom || host.includes(".")) &&
    !/^[0-9.]+$/.test(host) &&
    host.split(".").every((part) => label.test(part)) &&
    path
      .slice(1)
      .split("/")
      .every((part) => part && part !== "." && part !== "..") &&
    !reserved.test(path)
  );
}

function branch(value: string) {
  return (
    !!value &&
    value !== "HEAD" &&
    !value.startsWith("-") &&
    !/[\s\x00-\x1f\x7f-\x9f,:~^?*\[\\]/.test(value) &&
    !value.includes("..") &&
    !value.includes("@{") &&
    !value.endsWith(".") &&
    value.split("/").every((part) => part && !part.startsWith(".") && !part.endsWith(".lock")) &&
    new TextEncoder().encode(value).length <= 255
  );
}
export function validSelection(names: string[]) {
  return names.length <= 32 && new Set(names).size === names.length && names.every(branch);
}

const count = z.number().int().nonnegative();
const time = name
  .regex(/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,3})?Z$/)
  .refine((value) => Number.isFinite(Date.parse(value)))
  .nullable();
const revision = name.regex(/^[0-9a-f]{64}$/);
const oid = name.regex(/^[0-9a-f]{40}$/).nullable();
const direction = z.enum(["pull", "push"]);
const operator = name.regex(new RegExp("^" + checkPattern + "$"));
const endpoint = name.refine((url) => mirrorURL(url, false));
const change = z.object({
  ref: name.regex(/^refs\/(heads|tags)\/[^\x00-\x20\x7f-\x9f]+$/),
  action: z.enum(["create", "advance", "rewrite", "delete", "conflict"]),
  before: oid,
  after: oid,
});
export const intervals = {
  0: "Manual",
  3600: "Hourly",
  21600: "Every 6 hours",
  86400: "Daily",
};
const item = z
  .object({
    id,
    version: id,
    direction,
    remote: z.union([operator, z.literal("")]),
    url: endpoint,
    branches: z.array(name).refine(validSelection),
    tags: z.boolean(),
    policy: z.enum(["preserve", "exact"]),
    interval: count.refine((value) => Object.hasOwn(intervals, value)),
    on_push: z.boolean(),
    available: z.boolean(),
    state: z.enum([
      "preview_queued",
      "checking",
      "review",
      "sync_queued",
      "syncing",
      "active",
      "paused",
    ]),
    result: z.enum([
      "none",
      "preview",
      "synced",
      "unchanged",
      "verified",
      "conflict",
      "protected",
      "not_empty",
      "missing_source",
      "unavailable",
      "remote_error",
      "limit",
      "interrupted",
      "uncertain",
      "restored",
    ]),
    checked_at: time,
    next_at: time,
    digest: revision.nullable(),
    total: count,
    changes: z.array(change).max(25),
  })
  .refine(
    (m) =>
      (m.state === "review") === (m.digest !== null) &&
      (!m.on_push || m.direction === "push") &&
      (!!m.remote || mirrorURL(m.url, true)) &&
      m.changes.length <= m.total,
  );
export const mirrors = z.object({
  repository: name.regex(/^[a-z0-9][a-z0-9_-]{0,63}\/[a-z0-9][a-z0-9_-]{0,63}$/),
  mode: z.enum(modes),
  mode_version: id,
  visibility_version: count,
  configuration: z.enum(["ready", "absent", "invalid"]),
  custom: z.boolean(),
  remotes: z.array(z.object({ name: operator, url: endpoint, direction, revision })).max(32),
  items: z.array(item).max(8),
});
export type Mirrors = z.infer<typeof mirrors>;
export type Mirror = z.infer<typeof item>;
export function reconnect(data: Mirrors, link: Mirror) {
  if (link.direction === "pull" && data.mode === "hybrid") return;
  if (!link.remote)
    return data.custom && mirrorURL(link.url, true) ? { url: link.url, revision: "" } : undefined;
  if (data.configuration === "ready")
    return data.remotes.find(
      (r) => r.name === link.remote && r.url === link.url && r.direction === link.direction,
    );
}
