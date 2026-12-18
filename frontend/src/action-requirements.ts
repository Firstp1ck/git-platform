import { z } from "zod";
import type { Failure } from "./api";

/**
 * Branch Actions requirements as GET and POST .../actions/required_jobs report them.
 *
 * The checks mirror requirements.parse on the server and selected_jobs and requirements()
 * in cli/gp_actions.py, so the web refuses the same entries locally and the same malformed
 * replies. The server still owns every policy decision: protection, queue-only rules, Hybrid
 * mode and workflow triggers are checked only when it saves.
 */
export type Requirement = { path: string; job: string };
export type Rule = { branch: string; version: number; jobs: Requirement[]; queue: boolean };

/** requirements.MAX_REQUIREMENTS on the server. */
export const MAX_REQUIRED = 16;
const MAX_JOB_KEY = 128;
const MAX_PATH = 255;
const WORKFLOW_PATH = /^\.github\/workflows\/[^/\\$@\0]+\.(?:yml|yaml)$/;
const JOB_KEY = /^[A-Za-z_][A-Za-z0-9_-]*(?:\/[A-Za-z_][A-Za-z0-9_-]*)*$/;

/** True for text without an unpaired UTF-16 surrogate, which JSON cannot carry as UTF-8. */
export function wellFormed(value: string) {
  return !/[\ud800-\udbff](?![\udc00-\udfff])|(?<![\ud800-\udbff])[\udc00-\udfff]/.test(value);
}

/** The server separates requirements at LF and counts Unicode code points. */
export function validStoredPath(path: string) {
  return (
    !path.includes("\n") &&
    wellFormed(path) &&
    Array.from(path).length <= MAX_PATH &&
    WORKFLOW_PATH.test(path)
  );
}

/** The editor also refuses carriage returns in a submitted row. */
export function validPath(path: string) {
  return !path.includes("\r") && validStoredPath(path);
}

/** A stable job ID, including the slash-separated path of a job in a called workflow. */
export function validJob(job: string) {
  return job.length <= MAX_JOB_KEY && JOB_KEY.test(job);
}

/**
 * Orders text by Unicode code point, which equals the server's UTF-8 and Python order.
 * JavaScript's `<` compares UTF-16 units and puts some supplementary characters too early.
 */
export function compareText(a: string, b: string) {
  const x = Array.from(a);
  const y = Array.from(b);
  for (let i = 0; i < Math.min(x.length, y.length); i++) {
    const p = x[i]!.codePointAt(0)!;
    const q = y[i]!.codePointAt(0)!;
    if (p !== q) return p < q ? -1 : 1;
  }
  return x.length === y.length ? 0 : x.length < y.length ? -1 : 1;
}

/** The server's sort key: path first, then job, as a Python tuple compares. */
export function compareRequirement(a: Requirement, b: Requirement) {
  return compareText(a.path, b.path) || compareText(a.job, b.job);
}

function strictlySorted(jobs: Requirement[]) {
  return jobs.every((job, index) => index === 0 || compareRequirement(jobs[index - 1]!, job) < 0);
}

export function sameJobs(a: Requirement[], b: Requirement[]) {
  return (
    a.length === b.length && a.every((job, i) => job.path === b[i]!.path && job.job === b[i]!.job)
  );
}

/** One editable row. Path and job stay separate so a colon inside a path is never ambiguous. */
export type Row = { key: number; path: string; job: string };
export type RowProblem = { key: number; field: "path" | "job" | "list"; message: string };

/**
 * The sorted, canonical list from the rows, or the first problem.
 *
 * Values are checked exactly as typed. Nothing is trimmed, dropped or renamed, so the list
 * the administrator reviews is the list the server stores. An empty list is refused here:
 * removing every job is the separate Clear action.
 */
export function buildJobs(rows: Row[]): { jobs: Requirement[] } | { problem: RowProblem } {
  if (!rows.length)
    return {
      problem: {
        key: 0,
        field: "list",
        message:
          "A replacement needs at least one job. To remove every required job, use Clear required jobs instead.",
      },
    };
  const seen = new Set<string>();
  const jobs: Requirement[] = [];
  for (const [index, row] of rows.entries()) {
    const label = "Job " + (index + 1);
    if (!row.path)
      return {
        problem: { key: row.key, field: "path", message: label + " needs a workflow path." },
      };
    if (/[\r\n]/.test(row.path) || !validPath(row.path))
      return {
        problem: {
          key: row.key,
          field: "path",
          message:
            label +
            " needs a path such as .github/workflows/ci.yml: one file directly in .github/workflows ending in .yml or .yaml, at most 255 characters, without \\, $, @ or line breaks.",
        },
      };
    if (!row.job)
      return { problem: { key: row.key, field: "job", message: label + " needs a job ID." } };
    if (!validJob(row.job))
      return {
        problem: {
          key: row.key,
          field: "job",
          message:
            label +
            " needs a job ID of letters, digits, _ and -, starting with a letter or _, such as test or call/build for a job in a called workflow. At most 128 characters.",
        },
      };
    const key = row.path + "\0" + row.job;
    if (seen.has(key))
      return {
        problem: {
          key: row.key,
          field: "job",
          message: label + " repeats an earlier path and job. List each job once.",
        },
      };
    seen.add(key);
    jobs.push({ path: row.path, job: row.job });
  }
  if (jobs.length > MAX_REQUIRED)
    return {
      problem: {
        key: 0,
        field: "list",
        message: "List at most " + MAX_REQUIRED + " distinct jobs.",
      },
    };
  return { jobs: jobs.sort(compareRequirement) };
}

/** True for a branch name that can be sent at all. The server checks the Git rules. */
export function sendableBranch(branch: string) {
  return (
    !!branch &&
    wellFormed(branch) &&
    !/[\0-\x1f\x7f]/.test(branch) &&
    new TextEncoder().encode(branch).length <= 255
  );
}

/** The read path for one branch. Callers check `sendableBranch` first. */
export function requirementsPath(root: string, branch: string) {
  return root + "/actions/required_jobs?branch=" + encodeURIComponent(branch);
}

/** The write path. The branch travels in the body, never in a query. */
export function requirePath(root: string) {
  return root + "/actions/required_jobs";
}

const requirement = z
  .strictObject({ path: z.string(), job: z.string() })
  .refine((row) => validPath(row.path) && validJob(row.job));

/** A rule for exactly `branch`, with the shape, types, order and limits the server keeps. */
export function ruleFor(branch: string) {
  return z
    .strictObject({
      branch: z.string(),
      version: z.number().int().nonnegative().max(Number.MAX_SAFE_INTEGER),
      jobs: z.array(requirement).max(MAX_REQUIRED),
      queue: z.boolean(),
    })
    .refine(
      (rule) =>
        rule.branch === branch &&
        strictlySorted(rule.jobs) &&
        // SQL keeps queue checks only on a rule that still requires jobs.
        (rule.jobs.length > 0 || !rule.queue),
    );
}

/**
 * The read result: the current rule, or a server from before queue checks.
 *
 * An older server reports no queue choice, so a replacement could not say whether queue
 * checks stay on. The page shows that and offers no change.
 */
export type RuleRead = ({ kind: "current" } & Rule) | { kind: "legacy"; branch: string };
export function ruleRead(branch: string): z.ZodType<RuleRead> {
  const legacy = z
    .strictObject({
      branch: z.string(),
      version: z.number().int().nonnegative().max(Number.MAX_SAFE_INTEGER),
      jobs: z.array(requirement).max(MAX_REQUIRED),
    })
    .refine((rule) => rule.branch === branch && strictlySorted(rule.jobs));
  return z.union([
    ruleFor(branch).transform((rule) => ({ kind: "current" as const, ...rule })),
    legacy.transform(() => ({ kind: "legacy" as const, branch })),
  ]);
}

/**
 * Everything one request names, captured from a single fresh read of the rule.
 *
 * `before` is that read, so the review and the receipt check compare with what the
 * administrator saw. A retry reuses this target unchanged and never follows a newer rule.
 */
export type Target = {
  kind: "replace" | "clear";
  branch: string;
  version: number;
  jobs: Requirement[];
  queue: boolean;
  before: Rule;
};

export function replaceTarget(before: Rule, jobs: Requirement[], queue: boolean): Target {
  if (!jobs.length) throw new Error("A replacement needs at least one job.");
  return { kind: "replace", branch: before.branch, version: before.version, jobs, queue, before };
}

export function clearTarget(before: Rule): Target {
  return {
    kind: "clear",
    branch: before.branch,
    version: before.version,
    jobs: [],
    queue: false,
    before,
  };
}

/** True when the target already matches the rule it was reviewed against. */
export function unchanged(target: Target) {
  return sameJobs(target.jobs, target.before.jobs) && target.queue === target.before.queue;
}

/** The exact body, in the documented field order. Every value is a string. */
export function requireBody(target: Target, requestId: string) {
  return {
    branch: target.branch,
    version: String(target.version),
    jobs: target.jobs.map((job) => job.path + ":" + job.job).join("\n"),
    queue: target.queue ? "true" : "false",
    request_id: requestId,
  };
}

/**
 * The receipt for one request: the exact branch, canonical jobs and queue choice.
 *
 * The server advances the version only when something changed, so an identical selection
 * comes back at the reviewed version and any change at the next one. A replayed receipt is
 * the state recorded for this request and can be older than the current rule.
 */
export function receiptFor(target: Target) {
  const expected = unchanged(target) ? target.version : target.version + 1;
  return ruleFor(target.branch).refine(
    (rule) =>
      rule.version === expected && sameJobs(rule.jobs, target.jobs) && rule.queue === target.queue,
  );
}

export type Changes = { added: Requirement[]; removed: Requirement[]; kept: Requirement[] };
export function changes(before: Requirement[], after: Requirement[]): Changes {
  const key = (job: Requirement) => job.path + "\0" + job.job;
  const old = new Set(before.map(key));
  const next = new Set(after.map(key));
  return {
    added: after.filter((job) => !old.has(key(job))),
    removed: before.filter((job) => !next.has(key(job))),
    kept: after.filter((job) => old.has(key(job))),
  };
}

/** Codes after which the reviewed rule no longer matches what the server holds. */
export function staleRule(error: Failure) {
  return error.code === "policy_changed";
}

/**
 * Guidance for a change the server refused or did not confirm.
 *
 * Validation details come from the server and name only the submitted paths, so they are
 * shown; the server owns those rules.
 */
export function explainRequire(error: Failure, target: Target, retry = false) {
  const branch = "the rule for " + target.branch;
  if (error.uncertain)
    return error.code === "bad_response"
      ? "The reply did not confirm the change to " +
          branch +
          ". It may or may not have been recorded."
      : (error.status ? "The server did not confirm this request." : error.message) +
          " The change may or may not have been recorded.";
  if (error.status === 429) return error.message + " Nothing was changed by this attempt.";
  switch (error.code) {
    case "policy_changed":
      return (
        "The branch rule changed after version " +
        target.version +
        " was loaded, so nothing was saved. The current rule is loaded again. Review it before submitting a new change."
      );
    case "invalid_input":
      return "The server refused the change: " + error.message + " Nothing was saved.";
    case "request_id_conflict":
      return "The server already used this request ID for a different change. Nothing was saved by this attempt. Review the current rule to send a new request.";
    case "not_found":
      return "This server cannot change required Actions jobs from the web. Nothing was saved.";
    case "forbidden":
      return "Changing required Actions jobs needs repository administration. Access is being checked again.";
    case "auth_required":
      return "Your session ended. Sign in again, then review the change again.";
    case "csrf_failed":
      return retry
        ? "The session check failed. Retry after the session refreshes to recover the original result."
        : "The session check failed. Nothing was saved. Review the change again after the session refreshes.";
    case "limit_exceeded":
      return "The request exceeds the server's size limit. Nothing was saved.";
    case "recovery_required":
      if (retry)
        return "The server could not confirm the original change. Retry after repository recovery finishes.";
      return "The server is settling an earlier change. Nothing was saved. Ask the operator to reconcile the repository.";
    default:
      return (
        "The server refused the change" +
        (error.status ? " with HTTP " + error.status : "") +
        ". Nothing was saved."
      );
  }
}
