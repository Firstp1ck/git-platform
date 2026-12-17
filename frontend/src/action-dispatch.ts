import { z } from "zod";
import { id, type Failure } from "./api";
import { workflowPath, type PolicySummary } from "./action-policy";

/**
 * The latest enabled revision one dispatch request names, captured from a single
 * row of the latest-per-path list. Policy revisions are immutable, so the ID fixes
 * the path, version and approved commit. A retry reuses this target and never
 * follows a newer row in a refreshed list.
 */
export type DispatchTarget = Pick<PolicySummary, "id" | "path" | "version" | "source_commit">;

/** Why a latest-list row offers no manual run, or null when a writer may dispatch it. */
export function undispatchable(row: PolicySummary): "disabled" | "trigger" | null {
  if (!row.enabled) return "disabled";
  return row.triggers.includes("workflow_dispatch") ? null : "trigger";
}

/** Callers pass a row from the latest-per-path list and check `undispatchable` first. */
export function dispatchTarget(row: PolicySummary): DispatchTarget {
  if (undispatchable(row)) throw new Error("This policy does not allow a manual run.");
  const { id, path, version, source_commit } = row;
  return { id, path, version, source_commit };
}

export const fullCommit = /^[0-9a-f]{40}$/;

export type InputType = "text" | "number" | "boolean";
export const inputTypes: { value: InputType; label: string }[] = [
  { value: "text", label: "Text" },
  { value: "number", label: "Number" },
  { value: "boolean", label: "Boolean" },
];

/** One editable input row. `text` holds the value for Text and Number rows. */
export type InputRow = { key: number; name: string; type: InputType; text: string; flag: boolean };
export type InputValue = string | number | boolean;
export type InputName = { name: string; type: InputType };

// Mirrors cli/gp_actions_runs.py: the server stores whole numbers as integers,
// so larger magnitudes would round before they reach the workflow.
const SAFE = Number.MAX_SAFE_INTEGER;
/** The server's JSON limit for one dispatch request, envelope included. */
export const REQUEST_LIMIT = 1024 * 1024;
// A placeholder with the exact length of a request UUID, so the size check
// before confirmation matches the body that is later sent.
const UUID_PLACEHOLDER = "00000000-0000-4000-8000-000000000000";
const decimal = /^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?$/;

/** True for text the server can store: no NUL and no unpaired UTF-16 surrogate. */
export function clean(value: string) {
  return !value.includes("\0") && !/[\ud800-\udfff]/u.test(value);
}

/** A finite number within the safe integer range, or null. Blank text is not a number. */
export function parseNumber(text: string): number | null {
  const trimmed = text.trim();
  if (!decimal.test(trimmed)) return null;
  const value = Number(trimmed);
  if (!Number.isFinite(value)) return null;
  if (Number.isInteger(value) && Math.abs(value) > SAFE) return null;
  return value;
}

export type InputProblem = { key: number; field: "name" | "value"; message: string };

/**
 * Builds the inputs object from the rows, or reports the first problem.
 *
 * Names are kept exactly as typed, including keys such as `__proto__`, which
 * Object.fromEntries defines as ordinary data. The server owns declarations,
 * defaults and choices, so every name and value is otherwise left to it.
 */
export function buildInputs(
  rows: InputRow[],
): { inputs: Record<string, InputValue>; names: InputName[] } | { problem: InputProblem } {
  const seen = new Set<string>();
  const entries: [string, InputValue][] = [];
  for (const [index, row] of rows.entries()) {
    const label = "Input " + (index + 1);
    if (!row.name)
      return { problem: { key: row.key, field: "name", message: label + " needs a name." } };
    if (!clean(row.name))
      return {
        problem: {
          key: row.key,
          field: "name",
          message: label + " has a name with a NUL character or an unpaired surrogate.",
        },
      };
    if (seen.has(row.name))
      return {
        problem: {
          key: row.key,
          field: "name",
          message: label + " repeats the name of an earlier input. Use each name once.",
        },
      };
    seen.add(row.name);
    if (row.type === "boolean") entries.push([row.name, row.flag]);
    else if (row.type === "text") {
      if (!clean(row.text))
        return {
          problem: {
            key: row.key,
            field: "value",
            message: label + " contains a NUL character or an unpaired surrogate.",
          },
        };
      entries.push([row.name, row.text]);
    } else {
      const value = parseNumber(row.text);
      if (value === null)
        return {
          problem: {
            key: row.key,
            field: "value",
            message:
              label +
              " needs a finite decimal number such as 0, -2 or 1.25. Whole numbers must stay within ±" +
              SAFE.toLocaleString("en-US") +
              ".",
          },
        };
      entries.push([row.name, value]);
    }
  }
  return {
    inputs: Object.fromEntries(entries),
    names: rows.map(({ name, type }) => ({ name, type })),
  };
}

/** The exact dispatch body. A retry rebuilds it from the same attempt and request ID. */
export function dispatchBody(ref: string, inputs: Record<string, InputValue>, requestId: string) {
  return { ref, inputs, request_id: requestId };
}

/** The serialized size of the request, envelope included, before a request ID exists. */
export function requestBytes(ref: string, inputs: Record<string, InputValue>) {
  return new TextEncoder().encode(JSON.stringify(dispatchBody(ref, inputs, UUID_PLACEHOLDER)))
    .length;
}

/** The route for one target. The policy ID travels in the path, never in the body. */
export function dispatchPath(root: string, target: DispatchTarget) {
  return root + "/actions/" + target.id + "/dispatch";
}

const timestamp = z.string().regex(/^[0-9-]+T[0-9:.]+(?:Z|\+00:00)$/);
const label = (limit: number) =>
  z
    .string()
    .max(limit)
    .refine((value) => clean(value));
const slug = z.string().regex(/^[a-z0-9][a-z0-9_-]{0,63}$/);
const attemptStatus = z.enum([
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
]);
const summaryFields = [
  "id",
  "attempt_number",
  "admission_id",
  "status",
  "reason",
  "created_at",
] as const;

function number(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

// Python float() accepts Unicode decimal digits and underscores between digits.
// Number() alone also accepts hex, octal and binary strings that the server rejects.
function numericText(value: string): number {
  if (value.includes("\uFEFF")) return NaN;
  const decimalText = value
    .replaceAll("\u0085", " ")
    .trim()
    .replace(/\p{Nd}/gu, (digit) => {
      if (digit <= "9") return digit;
      // Decimal digit blocks consist of consecutive ordered sets of ten.
      const code = digit.codePointAt(0)!;
      let start = code;
      while (/\p{Nd}/u.test(String.fromCodePoint(start - 1))) start--;
      return String((code - start) % 10);
    });
  if (!/^[+\d.eE_-]+$/.test(decimalText) || /(?<!\d)_|_(?!\d)/.test(decimalText)) return NaN;
  return Number(decimalText.replaceAll("_", ""));
}

/**
 * Whether the server's normalized value can come from the submitted one.
 *
 * Mirrors normalized() in cli/gp_actions_runs.py. The server coerces "true" and
 * "false" text for boolean inputs and numeric text for number inputs, and stores
 * whole numbers as integers. Choices arrive as text and stay text.
 */
export function normalized(sent: InputValue, saved: unknown) {
  if (typeof sent === "boolean") return saved === sent;
  if (typeof sent === "number") return number(saved) && saved === sent;
  if (typeof saved === "string") return saved === sent;
  if (typeof saved === "boolean") return sent.toLowerCase() === (saved ? "true" : "false");
  return number(saved) && numericText(sent) === saved;
}

/** Saved inputs hold every submitted name with a compatible value; the server may add defaults. */
export function savedInputs(sent: Record<string, InputValue>, saved: unknown) {
  if (typeof saved !== "object" || saved === null || Array.isArray(saved)) return false;
  for (const [key, value] of Object.entries(saved)) {
    if (!key || !clean(key)) return false;
    if (typeof value === "string" ? !clean(value) : !number(value) && typeof value !== "boolean")
      return false;
  }
  return Object.entries(sent).every(
    ([key, value]) => Object.hasOwn(saved, key) && normalized(value, (saved as never)[key]),
  );
}

/** What one request sent, for checking its receipt. */
export type DispatchAttempt = {
  target: DispatchTarget;
  ref: string;
  inputs: Record<string, InputValue>;
};

/**
 * The receipt schema for one dispatch request.
 *
 * Mirrors dispatched() in cli/gp_actions_runs.py: a new workflow_dispatch run at
 * the submitted commit whose only attempt is the first manual attempt by the
 * signed-in user for the target policy and version. The receipt is saved at
 * admission, before advance_after_commit creates jobs. A later run detail
 * is not a dispatch receipt. Inputs pass through unparsed so names such as `__proto__`
 * remain data.
 */
export function dispatchedFor(attempt: DispatchAttempt, user: string) {
  const latest = z.strictObject({
    id,
    attempt_number: z.literal(1),
    admission_id: id,
    actor: slug,
    triggering_actor: slug,
    trigger_kind: z.literal("manual"),
    policy_id: id,
    policy_version: id,
    engine_revision: label(64).refine((value) => !!value.trim()),
    inputs: z.unknown(),
    status: attemptStatus,
    reason: label(64),
    diagnostics: z
      .array(z.custom<object>((v) => typeof v === "object" && v !== null && !Array.isArray(v)))
      .max(1000),
    created_at: timestamp,
    jobs: z.array(z.unknown()).length(0),
  });
  return z
    .strictObject({
      id,
      number: id,
      path: workflowPath,
      event_name: z.literal("workflow_dispatch"),
      source_commit: z.string().regex(fullCommit),
      created_at: timestamp,
      status: attemptStatus,
      reason: label(64),
      attempt_count: z.literal(1),
      latest_attempt: latest,
      attempts: z
        .array(
          z.strictObject({
            id,
            attempt_number: z.literal(1),
            admission_id: id,
            status: attemptStatus,
            reason: label(64),
            created_at: timestamp,
          }),
        )
        .length(1),
    })
    .refine((run) => {
      const first = run.latest_attempt;
      const summary = run.attempts[0];
      if (!summary) return false;
      return (
        run.path === attempt.target.path &&
        run.source_commit === attempt.ref &&
        run.status === first.status &&
        run.reason === first.reason &&
        // A manual dispatch records no event actor, so both name the submitter.
        first.actor === user &&
        first.triggering_actor === user &&
        first.policy_id === attempt.target.id &&
        first.policy_version === attempt.target.version &&
        summaryFields.every((key) => summary[key] === first[key]) &&
        savedInputs(attempt.inputs, first.inputs)
      );
    });
}
export type Dispatched = z.infer<ReturnType<typeof dispatchedFor>>;

/** Codes after which the list no longer shows what the server holds for this path. */
export function staleTarget(error: Failure) {
  return error.code === "actions_policy_changed" || error.code === "actions_policy_disabled";
}

/**
 * Guidance for a dispatch the server refused or did not confirm.
 *
 * Server error details can echo submitted input values.
 */
export function explainDispatch(error: Failure, target: DispatchTarget, retry = false) {
  const name = "policy #" + target.id;
  if (error.uncertain)
    return error.code === "bad_response"
      ? "The reply did not confirm a run for " + name + ". The run may or may not have started."
      : (error.status ? "The server did not confirm this request." : error.message) +
          " The run may or may not have started.";
  if (error.status === 429) return error.message + " Nothing was started by this attempt.";
  if (retry && error.code === "recovery_required")
    return "The server could not confirm the original run. Retry after repository recovery finishes.";
  if (error.code.startsWith("actions_input_"))
    return (
      (error.code === "actions_input_unknown"
        ? "The workflow does not declare one of the input names."
        : error.code === "actions_input_required"
          ? "The workflow requires an input that was not supplied."
          : error.code === "actions_input_choice"
            ? "A choice input received a value outside its declared options."
            : error.code === "actions_input_limit"
              ? "A text input exceeds the server's 4,096-byte limit."
              : error.code === "actions_input_unsupported_type"
                ? "The workflow declares an input type the server does not support."
                : "An input has a type the workflow does not accept.") +
      " Nothing was started. Compare the names and types with the workflow_dispatch inputs in the workflow file."
    );
  switch (error.code) {
    case "actions_policy_changed":
      return (
        "A newer version replaced " +
        name +
        " for this path, so nothing was started. Return to Actions and select the latest version."
      );
    case "actions_policy_disabled":
      return "The server reports that " + name + " is disabled, so nothing was started.";
    case "actions_trigger_not_approved":
      return (
        "The approved workflow for " + name + " does not allow manual runs. Nothing was started."
      );
    case "actions_approval_mismatch":
      return "The workflow or its local dependencies at this commit differ from the approved revision. Nothing was started. Use the approved commit or ask the owner to approve this one.";
    case "actions_execution_disabled":
      return "Actions execution is disabled on this server. Nothing was started. Ask the operator to enable it.";
    case "actions_pool_unavailable":
      return "No enabled runner pool matches a job in this workflow. Nothing was started. Ask the owner or operator to enroll a pool for its runs-on labels.";
    case "actions_queue_full":
      return "This repository has reached its limit of waiting runs. Nothing was started. Try again after earlier runs finish or are cancelled.";
    case "actions_invalid":
    case "actions_unsupported":
      return (
        "The server validated the workflow at this commit and found it " +
        error.code.slice("actions_".length) +
        ". Check the workflow diagnostics with the owner. Nothing was started."
      );
    case "workflow_not_found":
      return "The workflow file does not exist at this commit. Nothing was started. Check the commit.";
    case "commit_not_found":
    case "ref_not_found":
      return "The repository has no commit with this ID. Nothing was started. Check the commit.";
    case "request_id_conflict":
      return "The server already used this request ID for a different request. Nothing was started. Review the run again to send a new request.";
    case "limit_exceeded":
      return "The request exceeds the server's size limit. Nothing was started. Shorten the input values.";
    case "not_found":
      return (
        "The server could not find " +
        name +
        ", or it cannot start YAML workflows. Nothing was started."
      );
    case "invalid_input":
      return "The server refused the request fields. Nothing was started. Check the commit and inputs.";
    case "forbidden":
      return "Starting a run needs write access to this repository. Access is being checked again.";
    case "auth_required":
      return "Your session ended. Sign in again, then review the run again.";
    case "csrf_failed":
      return retry
        ? "The session check failed. Retry after the session refreshes to recover the original result."
        : "The session check failed. Nothing was started. Review the run again after the session refreshes.";
    default:
      return (
        "The server refused the run" +
        (error.status ? " with HTTP " + error.status : "") +
        ". Nothing was started."
      );
  }
}
