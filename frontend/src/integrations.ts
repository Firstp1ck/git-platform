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
const target = { name: label, generation: id, origin: z.string().regex(/^https:\/\/[a-z0-9.-]+$/) };
export const hooks = z.object({
  ...audience,
  configuration: z.enum(["ready", "absent", "invalid"]),
  destinations: z.array(z.object({ ...target, revision: z.string().regex(/^[a-f0-9]{64}$/) })),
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
export const deliveries = z.object({ items: z.array(summary), next: id.nullable() });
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
export const contributions = z.object({ items: z.array(proposal), next: id.nullable() });
export const contribution = proposal.extend({
  body: z.string(),
  base: name.nullable(),
  head: name.nullable(),
  base_oid: branchTip.shape.oid.nullable(),
  head_oid: branchTip.shape.oid.nullable(),
});
export const attribution = z.object({ tool: label.nullable() });
