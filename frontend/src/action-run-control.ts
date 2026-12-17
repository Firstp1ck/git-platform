import { validJob } from "./action-requirements";
import { run, terminalJob, type Run } from "./action-runs";
import type { Failure } from "./api";

export const finished = new Set(["succeeded", "failed", "cancelled", "invalidated", "rejected"]);
export type Selection = { kind: "cancel" | "full" | "failed" } | { kind: "jobs"; jobs: string[] };
export type Target = Pick<Run, "id" | "number" | "path" | "source_commit" | "attempt_count"> & {
  attemptId: number;
  selection: Selection;
};

export function parseJobs(text: string): string[] | string {
  const jobs = text.split(",").map((key) => key.trim());
  if (jobs.length > 256) return "Select at most 256 keys.";
  if (!jobs.every(validJob))
    return "Enter a job or call key of up to 128 characters in each position. Use letters, digits, underscores and hyphens. Start each path segment with a letter or underscore.";
  if (new Set(jobs).size !== jobs.length) return "Enter each key only once.";
  return jobs;
}

export function controlBody(selection: Selection, request_id: string) {
  switch (selection.kind) {
    case "failed":
      return { failed: true, request_id };
    case "jobs":
      return { jobs: selection.jobs, request_id };
    default:
      return { request_id };
  }
}

// A replay is relative to the original observation, even if the page now shows a later attempt.
export function controlReceipt(target: Target, user: string) {
  const { selection } = target;
  return run
    .refine((row) => {
      const latest = row.latest_attempt;
      if (
        !latest ||
        row.id !== target.id ||
        row.number !== target.number ||
        row.source_commit !== target.source_commit ||
        row.path !== target.path ||
        row.attempts[row.attempt_count - target.attempt_count]?.id !== target.attemptId ||
        !row.attempts.slice(1).every((item) => finished.has(item.status))
      )
        return false;
      if (selection.kind === "cancel") {
        if (latest.status === "invalidated") return latest.reason === "cancelled_before_permit";
        if (["pending", "rejected", "succeeded", "failed"].includes(latest.status)) return false;
        if (
          latest.status === "waiting" &&
          !["waiting_for_jobs", "queued", "concurrency_pending"].includes(latest.reason)
        )
          return false;
        return latest.jobs.every((job) => terminalJob.has(job.status) || job.cancel_requested);
      }
      // At admission only reused rows exist. Fresh jobs appear after the write commits.
      if (
        latest.attempt_number <= target.attempt_count ||
        latest.trigger_kind !== "manual" ||
        latest.triggering_actor !== user ||
        latest.policy_id === null ||
        latest.diagnostic_count ||
        latest.status !== "waiting" ||
        latest.reason !== "rerun_queued" ||
        latest.jobs.some((job) => job.reused_from === null)
      )
        return false;
      switch (selection.kind) {
        case "full":
          return latest.jobs.length === 0;
        case "failed":
          return latest.jobs.every((job) => job.status === "succeeded" || job.status === "skipped");
        case "jobs":
          return latest.jobs.every(
            (job) =>
              !selection.jobs.some((key) => job.job_id === key || job.job_id.startsWith(key + "/")),
          );
      }
    })
    .transform((row) => ({ number: row.attempt_count, status: row.status, reason: row.reason }));
}

export function refusal(error: Failure) {
  switch (error.code) {
    case "actions_run_finished":
      return "The attempt has already finished. Refresh the run.";
    case "actions_run_active":
      return "An attempt is active. Refresh the run and wait for it to finish.";
    case "actions_rerun_nothing_failed":
      return "No jobs failed or were cancelled in the latest attempt.";
    case "actions_rerun_unknown_job":
      return "The workflow has no matching job or call. Check the keys.";
    case "actions_rerun_requires_full":
      return "This run requires a whole rerun. No whole rerun was requested.";
    case "actions_rerun_unavailable":
      return "This run has no executable job plan.";
    case "actions_execution_disabled":
      return "Actions execution is disabled on this server.";
    case "request_id_conflict":
      return "The request ID was already used for another operation. Check current progress.";
    case "csrf_failed":
      return "The session check failed. Wait for the session to refresh.";
    case "not_found":
      return "The run or this operation is unavailable on this server.";
    default:
      return error.status === 429
        ? "Too many requests. Try again later."
        : "The server refused the request. Refresh the run and check your access.";
  }
}
