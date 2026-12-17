import { z } from "zod";
import { id } from "./api";
import { review, type ReviewSummary } from "./landing";
import {
  compareRequirement,
  MAX_REQUIRED,
  sameJobs,
  validJob,
  validStoredPath,
  wellFormed,
} from "./action-requirements";
import { jobStatuses } from "./action-runs";

const text = (limit: number) =>
  z
    .string()
    .refine(
      (value) => wellFormed(value) && !value.includes("\0") && Array.from(value).length <= limit,
    );
const cell = z.object({
  matrix_key: text(128),
  status: z.enum(jobStatuses),
  conclusion: z.enum(["", "success", "failure", "cancelled", "skipped"]),
});
const item = z.object({
  path: z.string().refine(validStoredPath),
  job: z.string().refine(validJob),
  status: z.enum([
    "success",
    "pending",
    "missing",
    "disabled",
    "stale",
    "failure",
    "cancelled",
    "skipped",
  ]),
  reason: text(64),
  run_id: id.nullable(),
  attempt_number: id.nullable(),
  cells: z.array(cell).max(512),
});
export type ActionCheck = z.infer<typeof item>;

function validEvidence(row: ActionCheck, source: "revision" | "candidate" | null) {
  const { run_id, attempt_number, status, reason, cells } = row;
  if (run_id === null) {
    if (attempt_number !== null || cells.length) return false;
    if (status === "disabled") return reason === "workflow_disabled";
    if (status === "pending") return source === "candidate" && reason === "event_pending";
    return (
      status === "missing" &&
      reason === (source ? "no_run_for_" + source : "comparison_unavailable")
    );
  }
  if (!source || !attempt_number || status === "disabled") return false;
  if (new Set(cells.map((c) => c.matrix_key)).size !== cells.length) return false;
  // Published authority and policy freshness are server-only. Never infer a pass from cells.
  if (status === "success")
    return (
      reason === "" &&
      cells.length > 0 &&
      cells.every((c) => c.status === "succeeded" && c.conclusion === "success")
    );
  if (status === "missing") return !cells.length;
  if (status === "stale") return reason === "policy_changed";
  return true;
}

const items = z
  .array(item)
  .max(MAX_REQUIRED)
  .refine((rows) => rows.every((row, i) => i === 0 || compareRequirement(rows[i - 1]!, row) < 0));
export const actionChecks = z
  .object({
    generation: id,
    revision: review.shape.revision,
    items,
    queue: z
      .object({
        attempt_id: id,
        commit: z.string().regex(/^[a-f0-9]{40}$/),
        ref: z.string(),
        items,
      })
      .nullable(),
  })
  .refine(
    (data) =>
      data.items.every((row) => validEvidence(row, data.revision ? "revision" : null)) &&
      (!data.queue ||
        (data.items.length > 0 &&
          sameJobs(data.items, data.queue.items) &&
          data.queue.items.every((row) => validEvidence(row, "candidate")))),
  );

export function matchesReview(
  data: z.infer<typeof actionChecks>,
  summary: ReviewSummary,
  number: number,
) {
  const { generation, revision, attempt } = summary;
  const { queue } = data;
  return (
    data.generation === generation &&
    data.revision?.base_oid === revision?.base_oid &&
    data.revision?.head_oid === revision?.head_oid &&
    data.revision?.merge_base_oid === revision?.merge_base_oid &&
    (!queue ||
      (summary.state === "open" &&
        !!revision &&
        attempt?.id === queue.attempt_id &&
        attempt.queued &&
        attempt.status === "waiting" &&
        attempt.number === number &&
        attempt.generation === generation &&
        attempt.base_oid === revision.base_oid &&
        attempt.head_oid === revision.head_oid &&
        queue.ref ===
          `refs/heads/gh-readonly-queue/${summary.policy.branch}/pr-${number}-${revision.head_oid}`))
  );
}
