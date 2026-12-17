import { z } from "zod";
import { id } from "./api";
import { validEnvironment } from "./action-variables";
import { wellFormed } from "./action-requirements";
import {
  matchReviews,
  waitingForReview,
  terminalJob,
  type Run,
  type PendingReviews,
  type Review,
} from "./action-runs";

export type Decision = "approved" | "rejected";
export type Selection = { run: number; attempt: number; environment: string; gates: Review[] };
export type Submission = Selection & { state: Decision; comment: string; request_id: string };

export function reviewGroups(run: Run, list: PendingReviews) {
  const matched = matchReviews(run, list);
  if (!matched || matched.size !== list.items.length) return null;
  // Timer-only waits have no pending gate. Every listed gate must identify a distinct job.
  for (const job of waitingForReview(run.latest_attempt)) {
    const rows = matched.get(job.id);
    if (rows && (rows.length !== 1 || rows[0]!.job_name !== job.name)) return null;
  }
  const groups = new Map<string, Selection>();
  for (const gate of list.items) {
    if (!validEnvironment(gate.environment)) return null;
    const key = gate.environment.toLowerCase();
    const group = groups.get(key) ?? {
      run: run.id,
      attempt: list.attempt,
      environment: gate.environment,
      gates: [],
    };
    group.gates.push(gate);
    groups.set(key, group);
  }
  return [...groups.values()];
}

export function validComment(comment: string) {
  return wellFormed(comment) && !comment.includes("\0") && Array.from(comment).length <= 1000;
}

export function reviewBody({ environment, gates, state, comment, request_id }: Submission) {
  return {
    environments: environment,
    gates: gates.map((g) => g.id).join(","),
    state,
    comment,
    request_id,
  };
}

export function reviewReceipt(submission: Submission) {
  const expected = new Map(submission.gates.map((g) => [g.id, g]));
  return z
    .object({
      run_id: z.literal(submission.run),
      attempt: z.literal(submission.attempt),
      items: z.array(
        z.object({
          id,
          environment: z.string(),
          job_id: z.string(),
          matrix_key: z.string(),
          status: z.string(),
        }),
      ),
    })
    .refine(
      ({ items }) =>
        items.length === expected.size &&
        new Set(items.map((row) => row.id)).size === items.length &&
        items.every((row) => {
          const gate = expected.get(row.id);
          return (
            gate &&
            row.environment === gate.environment &&
            row.job_id === gate.job_id &&
            row.matrix_key === gate.matrix_key &&
            (row.status === submission.state ||
              row.status === "expired" ||
              row.status === "invalidated" ||
              terminalJob.has(row.status))
          );
        }),
    );
}
export type Receipt = z.infer<ReturnType<typeof reviewReceipt>>;
