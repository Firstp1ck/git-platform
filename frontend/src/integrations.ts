import { z } from "zod";
import { id, name, repo } from "./api";
import { branchTip } from "./distribution";
import { checkPattern } from "./landing";

const label = z.string().regex(new RegExp("^" + checkPattern + "$"));
const version = z.number().int().nonnegative();
const visibility = repo.shape.visibility;
const audience = { visibility, visibility_version: version };
export const events = [
  "issue.opened",
  "pull.opened",
  "pull.merged",
  "release.published",
  "run.completed",
] as const;
const event = z.enum(events);
const target = {
  name: label,
  generation: id,
  origin: z.string().regex(/^https:\/\/[a-z0-9.-]+$/),
};
const revision = z.string().regex(/^[a-f0-9]{64}$/);
export const hooks = z.object({
  ...audience,
  configuration: z.enum(["ready", "absent", "invalid"]),
  destinations: z.array(z.object({ ...target, revision })),
  items: z.array(
    z.object({
      ...target,
      id,
      events: z.array(event),
      visibility,
      active: z.boolean(),
      missed: version,
      last_missed_at: name.nullable(),
    }),
  ),
});
export type Hooks = z.infer<typeof hooks>;
const plainText = (limit: number) =>
  name.refine(
    (value) =>
      !!value.trim() && Array.from(value).length <= limit && !/[\p{C}\u2028\u2029]/u.test(value),
  );
const manifest = z.object({
  manifestVersion: z.literal(1),
  title: plainText(80),
  description: plainText(500),
  version: plainText(32),
  allowedEvents: z
    .array(event)
    .min(1)
    .max(events.length)
    .refine((values) => new Set(values).size === values.length),
  helpPath: z
    .string()
    .regex(/^\/[a-zA-Z0-9/._-]{0,255}$/)
    .refine(
      (path) =>
        !path.includes("//") && !path.split("/").some((part) => part === "." || part === ".."),
    )
    .optional(),
});
export type Manifest = z.infer<typeof manifest>;
const binding = { name: label, revision };
export const extensions = z
  .object({
    configuration: hooks.shape.configuration,
    destinations: z.array(z.object({ ...binding, manifest: manifest.nullable() })).max(32),
    subscriptions: z.array(z.object({ ...binding, id })).max(32),
  })
  .refine(
    ({ destinations, subscriptions }) =>
      new Set(destinations.map((d) => d.name)).size === destinations.length &&
      new Set(subscriptions.map((s) => s.id)).size === subscriptions.length &&
      new Set(subscriptions.map((s) => s.name)).size === subscriptions.length,
  );
export type Extensions = z.infer<typeof extensions>;

export function matchesCatalog(data: Hooks, catalog: Extensions) {
  return (
    data.configuration === catalog.configuration &&
    data.destinations.length === catalog.destinations.length &&
    data.destinations.every((d, index) => {
      const entry = catalog.destinations[index];
      return entry?.name === d.name && entry.revision === d.revision;
    })
  );
}

export function installedManifest(item: Hooks["items"][number], catalog?: Extensions) {
  const approved = catalog?.subscriptions.find((s) => s.id === item.id && s.name === item.name);
  return catalog?.destinations.find(
    (d) => d.name === item.name && d.revision === approved?.revision,
  )?.manifest;
}

export const statuses = ["waiting", "sending", "delivered", "failed", "stopped"] as const;
const attempt = z.object({
  number: id.max(4),
  started_at: name,
  finished_at: name.nullable(),
  outcome: z.enum(["sending", "accepted", "rejected", "transport", "timeout", "interrupted"]),
  http_status: id.nullable(),
  uncertain: z.boolean(),
});
const summary = z.object({
  id,
  hook: id,
  name: label,
  delivery: name,
  event,
  occurred_at: name,
  subject_id: id,
  oid: branchTip.shape.oid.nullable(),
  status: z.enum(statuses),
  attempt_count: version.max(4),
  last: attempt.nullable(),
  next_at: name.nullable(),
});
export const deliveries = z.object({
  items: z.array(summary),
  next: id.nullable(),
});
export const delivery = summary.extend({ attempts: z.array(attempt).max(4) });
export type Delivery = z.infer<typeof delivery>;
export function retryDeadline(item: Delivery) {
  return Date.parse(item.occurred_at) + 24 * 60 * 60 * 1000;
}

export function canRetry(item: Delivery, subscriptions: Hooks, now: number) {
  return (
    item.status === "waiting" &&
    item.last !== null &&
    item.last.number === item.attempt_count &&
    item.attempt_count < 4 &&
    item.last.finished_at !== null &&
    item.last.outcome !== "accepted" &&
    item.last.outcome !== "sending" &&
    now < retryDeadline(item) &&
    subscriptions.configuration === "ready" &&
    subscriptions.items.some((s) => s.id === item.hook && s.active)
  );
}

export const modes = {
  hold: "Hold for owner review",
  allow: "Publish immediately",
  decline: "Decline automated contributions",
};
export const policy = z.object({
  ...audience,
  version,
  mode: z.enum(["decline", "hold", "allow"]),
});
export const states = ["pending", "accepted", "rejected"] as const;
const proposal = z.object({
  id,
  kind: z.enum(["issue", "pull"]),
  tool: label,
  sponsor: name,
  title: name,
  visibility,
  state: z.enum(states),
  number: id.nullable(),
  created_at: name,
});
export const contributions = z.object({
  items: z.array(proposal),
  next: id.nullable(),
});
export const contribution = proposal.extend({
  body: z.string(),
  base: name.nullable(),
  head: name.nullable(),
  base_oid: branchTip.shape.oid.nullable(),
  head_oid: branchTip.shape.oid.nullable(),
});
export const attribution = z.object({ tool: label.nullable() });
