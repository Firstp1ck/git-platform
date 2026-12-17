import { z } from "zod";
import { id } from "./api";
import { workflowPath } from "./action-policy";

/**
 * Read documents for YAML Actions runs: the member list, one run and the pending
 * environment reviews of its latest attempt.
 *
 * Shapes follow backend/hosting/actions/scheduler.py (serialize_run, serialize_attempt,
 * serialize_job, serialize_step), hosting/api.py (newest) and environments.pending, and the
 * checks mirror cli/gp_actions_inspect.py. Only malformed annotations fail locally.
 *
 * Input and ordinary step output values never leave this module: parsing replaces them with a count,
 * so no component, URL, storage entry or error can show them.
 */

const timestamp = z
  .string()
  .regex(/^[0-9-]+T[0-9:.]+(?:Z|\+00:00)$/)
  .refine((value) => !Number.isNaN(Date.parse(value)));
const clean = (value: string) => !value.includes("\0") && !/[\ud800-\udfff]/u.test(value);
// Python counts code points, so the server's column limits do too.
const points = (value: string) => Array.from(value).length;
/** Any clean text, possibly empty, within the model's column limit when it has one. */
const string = (limit?: number) =>
  z.string().refine((value) => clean(value) && (limit === undefined || points(value) <= limit));
/** Nonblank clean text within the limit. */
const text = (limit: number) => string(limit).refine((value) => value.trim() !== "");
const slug = z.string().regex(/^[a-z0-9][a-z0-9_-]{0,63}$/);
const count = z
  .number()
  .int()
  .min(0)
  .max(2 ** 53 - 1);
const integer = z.number().int();
const valuesObject = z.custom<Record<string, unknown>>(
  (value) =>
    typeof value === "object" &&
    value !== null &&
    !Array.isArray(value) &&
    Object.keys(value).every(clean),
);
const valuesHidden = valuesObject.transform((value) => Object.keys(value).length);

export const attemptStatuses = [
  "pending",
  "rejected",
  "invalidated",
  "waiting",
  "leased",
  "running",
  "cleaning",
  "cancelling",
  "recovery_required",
  "succeeded",
  "failed",
  "cancelled",
] as const;
export const jobStatuses = [
  "waiting",
  "leased",
  "running",
  "cleaning",
  "cancelling",
  "recovery_required",
  "succeeded",
  "failed",
  "cancelled",
  "skipped",
] as const;
// scheduler.rerun copies only finished rows into a later attempt.
export const terminalJob = new Set<string>(["succeeded", "failed", "cancelled", "skipped"]);
export const stepPhases = ["setup", "main", "post", "cleanup"] as const;
const stepStatuses = ["pending", "running", "completed", "skipped", "failed", "cancelled"] as const;

const step = z.object({
  ordinal: id,
  phase: z.enum(stepPhases),
  // The validator's full step identity can exceed the model's column, so no cap applies.
  step_id: string(),
  name: string(),
  status: z.enum(stepStatuses),
  outcome: string(16),
  conclusion: string(16),
  exit_code: integer.nullable(),
  signal_num: integer.nullable(),
  outputs: valuesObject,
  started_at: timestamp.nullable(),
  finished_at: timestamp.nullable(),
});

const job = z
  .object({
    id,
    call_path: text(255),
    job_id: text(128),
    // The server falls back to the job key only when the plan's name is empty.
    name: string().refine((value) => value !== ""),
    matrix_key: string(128),
    reused_from: id.nullable(),
    runner_label: string(64),
    job_digest: z.string().regex(/^[0-9a-f]{64}$/),
    status: z.enum(jobStatuses),
    conclusion: z.enum(["", "success", "failure", "cancelled", "skipped"]),
    reason: string(64),
    cancel_requested: z.boolean(),
    created_at: timestamp,
    started_at: timestamp.nullable(),
    finished_at: timestamp.nullable(),
    published_at: timestamp.nullable(),
    log_expires_at: timestamp.nullable(),
    logs_available: z.boolean(),
    logs_expired: z.boolean(),
    claim_generation: count,
    cleanup_verified: z.boolean(),
    steps: z.array(step),
  })
  .refine((row) => {
    // serialize_job orders a claim's steps by phase name, then ordinal, each pair once.
    for (let index = 1; index < row.steps.length; index++) {
      const previous = row.steps[index - 1]!;
      const current = row.steps[index]!;
      if (
        previous.phase > current.phase ||
        (previous.phase === current.phase && previous.ordinal >= current.ordinal)
      )
        return false;
    }
    return (
      !(row.logs_available && row.logs_expired) &&
      (!row.logs_available || row.published_at !== null) &&
      // Without a claim the job reports generation 0, no steps and no cleanup proof.
      (row.claim_generation > 0 || (!row.steps.length && !row.cleanup_verified)) &&
      // A reused row is a finished copy that points at the earlier row that ran.
      (row.reused_from === null || (row.reused_from < row.id && terminalJob.has(row.status)))
    );
  });

const attempt = z
  .object({
    id,
    attempt_number: id,
    admission_id: id,
    actor: slug,
    triggering_actor: slug,
    trigger_kind: z.enum(["automatic", "manual"]),
    policy_id: id.nullable(),
    policy_version: id.nullable(),
    engine_revision: text(64),
    inputs: valuesHidden,
    status: z.enum(attemptStatuses),
    reason: string(64),
    diagnostics: z.array(valuesHidden),
    created_at: timestamp,
    jobs: z.array(job),
  })
  .refine((row) => {
    // admission.admit records a policy for every attempt it does not reject.
    if ((row.policy_id === null) !== (row.policy_version === null)) return false;
    if (row.policy_id === null && row.status !== "rejected") return false;
    const ids = new Set<number>();
    const identities = new Set<string>();
    let previous = 0;
    for (const item of row.jobs) {
      // serialize_attempt orders jobs by row ID; each graph node appears once.
      if (item.id <= previous) return false;
      previous = item.id;
      ids.add(item.id);
      identities.add(jobIdentity(item));
    }
    return (
      identities.size === row.jobs.length &&
      // Only a rerun copies rows from an earlier attempt, and never a row of its own.
      row.jobs.every(
        (item) =>
          item.reused_from === null || (row.attempt_number > 1 && !ids.has(item.reused_from)),
      )
    );
  })
  .transform(({ inputs, diagnostics, ...rest }) => ({
    ...rest,
    input_count: inputs,
    diagnostic_count: diagnostics.length,
  }));

const summaryFields = [
  "id",
  "attempt_number",
  "admission_id",
  "status",
  "reason",
  "created_at",
] as const;
const summary = z.object({
  id,
  attempt_number: id,
  admission_id: id,
  status: z.enum(attemptStatuses),
  reason: string(64),
  created_at: timestamp,
});
export type AttemptSummary = z.infer<typeof summary>;

const rawRun = z
  .object({
    id,
    number: id,
    path: workflowPath.refine((value) => new TextEncoder().encode(value).length <= 255),
    event_name: text(64),
    source_commit: z.string().regex(/^[0-9a-f]{40}$/),
    created_at: timestamp,
    status: z.enum(attemptStatuses),
    reason: string(64),
    attempt_count: count,
    latest_attempt: attempt.nullable(),
    attempts: z.array(summary),
  })
  .refine((row) => {
    const history = row.attempts;
    const total = row.attempt_count;
    // Attempt numbers count up from 1 without gaps and come newest first.
    if (history.length !== total) return false;
    if (history.some((item, index) => item.attempt_number !== total - index)) return false;
    if (new Set(history.map((item) => item.id)).size !== total) return false;
    if (new Set(history.map((item) => item.admission_id)).size !== total) return false;
    const latest = row.latest_attempt;
    if (latest === null) return total === 0 && row.status === "rejected" && row.reason === "";
    const newest = history[0];
    return (
      newest !== undefined &&
      row.status === latest.status &&
      row.reason === latest.reason &&
      summaryFields.every((key) => newest[key] === latest[key])
    );
  });

const annotationText = z.string().refine((value) => !/[\ud800-\udfff]/u.test(value));
// Project only masked fields. Matcher owners are unmasked configuration metadata.
const annotation = z.object({
  level: z.enum(["error", "warning", "notice"]),
  message: annotationText,
  title: annotationText.optional(),
  file: annotationText.optional(),
  line: annotationText.optional(),
  col: annotationText.optional(),
});
export type Annotation = z.infer<typeof annotation>;

function readAnnotations(value: unknown) {
  if (!Array.isArray(value)) return null;
  const result: Annotation[] = [];
  for (const record of value) {
    const parsed = annotation.safeParse(record);
    if (!parsed.success) return null;
    result.push(parsed.data);
  }
  return result.length ? result : undefined;
}

function projectJob(row: z.infer<typeof job>, detail: boolean) {
  const steps = row.steps.map(({ outputs, ...rest }) => {
    const reserved = Object.hasOwn(outputs, "_annotations");
    const output_count = Object.keys(outputs).length - Number(reserved);
    const annotations =
      detail && reserved && row.logs_available && row.published_at !== null
        ? readAnnotations(outputs._annotations)
        : undefined;
    return { ...rest, output_count, ...(annotations !== undefined && { annotations }) };
  });
  return { ...row, steps };
}

function runSchema(detail: boolean) {
  return rawRun.transform(({ latest_attempt, ...rest }) => ({
    ...rest,
    latest_attempt: latest_attempt && {
      ...latest_attempt,
      jobs: latest_attempt.jobs.map((row) => projectJob(row, detail)),
    },
  }));
}
export const run = runSchema(false);
export const runDetail = runSchema(true);
export type Run = z.infer<typeof run>;
export type Attempt = NonNullable<Run["latest_attempt"]>;
export type Job = Attempt["jobs"][number];
export type Step = Job["steps"][number];

export const runsPage = z.object({ items: z.array(run).max(50), next: id.nullable() });
export type RunsPage = z.infer<typeof runsPage>;

/**
 * True when a page is newest first, below the requested cursor, numbered uniquely, and its
 * `next` cursor names its own last row, as hosting/api.newest builds it.
 */
export function consistentPage(page: RunsPage, before: number | null) {
  let bound = before;
  const numbers = new Set<number>();
  for (const row of page.items) {
    if (bound !== null && row.id >= bound) return false;
    bound = row.id;
    numbers.add(row.number);
  }
  if (numbers.size !== page.items.length) return false;
  return page.next === null || (!!page.items.length && page.next === bound);
}

const review = z.object({
  id,
  environment: text(255),
  job_id: text(128),
  job_name: string().refine((value) => value !== ""),
  matrix_key: string(128),
  wait_timer_ends_at: timestamp.nullable(),
  expires_at: timestamp,
  current_user_can_approve: z.boolean(),
});
export type Review = z.infer<typeof review>;
export const pendingReviews = z
  .object({ run_id: id, attempt: id, items: z.array(review) })
  .refine(({ items }) => new Set(items.map((item) => item.id)).size === items.length);
export type PendingReviews = z.infer<typeof pendingReviews>;

/** The server's unique identity of a job within one attempt. */
function jobIdentity(job: Pick<Job, "call_path" | "job_id" | "matrix_key">) {
  return JSON.stringify([job.call_path, job.job_id, job.matrix_key]);
}

/** Latest-attempt jobs that wait for an environment review or timer. */
export function waitingForReview(latest: Attempt | null) {
  return (
    latest?.jobs.filter(
      (job) => job.status === "waiting" && job.reason === "environment_pending",
    ) ?? []
  );
}

/**
 * Pending reviews per waiting job ID, or null when the list belongs to another run or attempt.
 *
 * A review names a job by key and matrix cell but not by call path, so a review that could
 * belong to more than one waiting job is attached to none of them. A job without an entry
 * has no listed review, which never means it was approved.
 */
export function matchReviews(run: Run, reviews: PendingReviews) {
  const latest = run.latest_attempt;
  if (!latest || reviews.run_id !== run.id || reviews.attempt !== latest.attempt_number)
    return null;
  const waiting = waitingForReview(latest);
  const result = new Map<number, Review[]>();
  for (const item of reviews.items) {
    const owners = waiting.filter(
      (job) => job.job_id === item.job_id && job.matrix_key === item.matrix_key,
    );
    if (owners.length !== 1) continue;
    const owner = owners[0]!.id;
    result.set(owner, [...(result.get(owner) ?? []), item]);
  }
  return result;
}

/** Elapsed milliseconds between two recorded times, or null when either is missing or out of order. */
export function elapsed(start: string | null, end: string | null) {
  if (start === null || end === null) return null;
  const value = Date.parse(end) - Date.parse(start);
  return Number.isFinite(value) && value >= 0 ? value : null;
}

export function formatDuration(ms: number) {
  if (ms < 1000) return ms + " ms";
  const seconds = Math.floor(ms / 1000);
  if (seconds < 60) return (ms / 1000).toFixed(1).replace(/\.0$/, "") + " s";
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return minutes + " min " + (seconds % 60) + " s";
  return Math.floor(minutes / 60) + " h " + (minutes % 60) + " min";
}

/** The shared outcome class for a run, job or step status. */
export function tone(status: string) {
  switch (status) {
    case "succeeded":
    case "completed":
      return "success";
    case "failed":
    case "rejected":
    case "invalidated":
      return "failed";
    case "recovery_required":
      return "recovery_required";
    case "leased":
    case "running":
    case "cleaning":
      return "running";
    default:
      return "";
  }
}

export function words(value: string) {
  return value.replaceAll("_", " ");
}
