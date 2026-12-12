import { z } from "zod";
import { id, lifecycle, name } from "./api";

export const checkPattern = "[a-z0-9][a-z0-9_\\-]{0,31}";
const context = z.string().regex(new RegExp("^" + checkPattern + "$"));
export const policy = z.object({
  branch: name,
  version: z.number().int().nonnegative(),
  protected: z.boolean(),
  approvals: z.number().int().min(0).max(10),
  checks: z.array(context).max(16),
  queue_only: z.boolean(),
});
export const policies = z.object({ items: z.array(policy).max(32) });
export type Policy = z.infer<typeof policy>;
const sha = z.string().regex(/^[a-f0-9]{40}$/);
const tips = z.object({ base_oid: sha, head_oid: sha });
const record = tips.extend({ id, actor: name, generation: id, created_at: name });
const vote = record.extend({ decision: z.enum(["approve", "request_changes", "withdraw"]) });
const check = record.extend({
  producer: z.literal("manual"),
  name: context,
  status: z.enum(["pending", "success", "failure", "cancelled"]),
});
export const decisions = z.object({
  items: z.array(vote.extend({ body: z.string() })),
  next: id.nullable(),
});
export const checks = z.object({ items: z.array(check), next: id.nullable() });
const attemptRow = record.extend({
  number: id,
  method: z.enum(["merge", "squash"]),
  queued: z.boolean(),
  status: z.enum([
    "waiting",
    "publishing",
    "merged",
    "cancelled",
    "stale",
    "blocked",
    "conflict",
    "failed",
    "recovery_required",
  ]),
  reason: name.nullable(),
});
export const attempts = z.object({ items: z.array(attemptRow), next: id.nullable() });
export const attempt = attemptRow
  .extend({
    result: z
      .object({
        oid: sha,
        tree: sha,
        parents: z.array(sha).min(1).max(2),
        verified: z.boolean(),
        reachable: z.boolean().nullable(),
      })
      .nullable(),
  })
  .refine(({ status, result, method, base_oid, head_oid }) =>
    result === null
      ? status !== "merged"
      : status === "merged" &&
        (result.verified || result.reachable === null) &&
        result.parents[0] === base_oid &&
        (method === "merge" ? result.parents[1] === head_oid : result.parents.length === 1),
  );
export type Attempt = z.infer<typeof attempt>;
export const review = z.object({
  state: lifecycle,
  generation: id,
  revision: tips.extend({ merge_base_oid: sha }).nullable(),
  policy,
  decisions: z.array(vote),
  checks: z.array(check),
  blockers: z.array(
    z.enum([
      "recovery_required",
      "merged",
      "closed",
      "comparison_unavailable",
      "empty_change",
      "active_attempt",
      "changes_requested",
      "approvals_missing",
      "checks_required",
      "queue_only",
      "queue_waiting",
    ]),
  ),
  attempt: attempt.nullable(),
  can_decide: z.boolean(),
  can_report: z.boolean(),
  can_manage: z.boolean(),
});
export type ReviewSummary = z.infer<typeof review>;
export function pin(summary: ReviewSummary) {
  const { generation, revision } = summary;
  return (
    revision && {
      generation: String(generation),
      base_oid: revision.base_oid,
      head_oid: revision.head_oid,
    }
  );
}
export function fingerprint(summary: ReviewSummary) {
  return [summary.generation, summary.revision?.base_oid, summary.revision?.head_oid].join("/");
}

export type Receipt = { id: number; queued: boolean; payload: Record<string, string> };
export function matchesReceipt(item: Attempt, number: number, { id, queued, payload }: Receipt) {
  return (
    item.number === number &&
    item.id === id &&
    item.queued === queued &&
    item.method === payload.method &&
    String(item.generation) === payload.generation &&
    item.base_oid === payload.base_oid &&
    item.head_oid === payload.head_oid
  );
}

// Status can advance between the summary and receipt reads in either order.
export function newerStatus(detail: Attempt, summary: Attempt) {
  const rank = (item: Attempt) => {
    switch (item.status) {
      case "waiting":
        return 0;
      case "publishing":
        return 1;
      case "recovery_required":
        return 2;
      default:
        return 3;
    }
  };
  return rank(summary) > rank(detail) ? summary : detail;
}
