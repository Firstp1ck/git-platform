import { z } from "zod";
import { id } from "./api";
import { wellFormed } from "./action-requirements";
import { validEnvironment } from "./action-variables";
import { slug } from "./routes";

const instant = z
  .string()
  .regex(/^(?!0000)\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,3})?Z$/)
  .refine(
    (s) =>
      Number.isFinite(Date.parse(s)) && new Date(s).toISOString().slice(0, 19) === s.slice(0, 19),
  );
const text = z.string().refine((s) => !s.includes("\0") && wellFormed(s));
const comment = text.refine((s) => Array.from(s).length <= 1000);
const user = z.string().regex(slug);
const state = z.enum([
  "waiting",
  "queued",
  "in_progress",
  "success",
  "failure",
  "error",
  "inactive",
  "pending",
]);
const delivery = z.enum(["pending", "sending", "unresolved", "accepted", "rejected", "stopped"]);
const fields = {
  id,
  environment: z.string().refine(validEnvironment),
  revision: id,
  run_id: id,
  attempt_number: id,
  job_id: id,
  job: text.refine((s) => !!s.trim()),
  matrix_key: text,
  sha: z.string().regex(/^[a-f0-9]{40}$/),
  ref: text,
  actor: user,
  reviewer: user.nullable(),
  decided_at: instant.nullable(),
  url: text,
  digest: z.string().regex(/^[a-f0-9]{64}$/),
  created_at: instant,
  state,
  receiver_state: delivery.nullable(),
};
const summary = z.strictObject(fields);
function validReview(row: z.infer<typeof summary>) {
  return row.decided_at === null
    ? row.reviewer === null
    : row.reviewer !== null && Date.parse(row.decided_at) >= Date.parse(row.created_at);
}

export function deploymentPage(before: string | null, environment: string | null) {
  return z
    .strictObject({ items: z.array(summary.refine(validReview)).max(50), next: id.nullable() })
    .refine(({ items, next }) => {
      let previous = before === null ? Infinity : Number(before);
      for (const item of items) {
        if (
          item.id >= previous ||
          (environment && item.environment.toLowerCase() !== environment.toLowerCase())
        )
          return false;
        previous = item.id;
      }
      return next === null || next === items.at(-1)?.id;
    });
}

const status = z
  .strictObject({
    state,
    // Job reports preserve control characters. Escape them at the display boundary.
    description: z.string().refine(wellFormed),
    environment_url: text,
    log_url: text,
    created_at: instant,
    source: z.enum(["server", "job", "receiver"]),
  })
  .refine((s) => {
    if (s.source === "job") return s.state !== "waiting" && !s.environment_url;
    if (s.description.includes("\0")) return false;
    if (s.source === "receiver")
      return (
        ["pending", "success", "failure", "error"].includes(s.state) &&
        !s.environment_url &&
        !s.log_url
      );
    return s.state !== "pending" && !s.log_url;
  });
export function jobResult(statuses: z.infer<typeof status>[]) {
  return statuses.find(
    (s) => s.source === "server" && ["success", "failure", "error"].includes(s.state),
  );
}

const count = z.number().int().nonnegative();
const http = id.min(200).max(599).nullable();
const attempt = z
  .strictObject({
    number: id,
    started_at: instant,
    finished_at: instant.nullable(),
    outcome: z.enum([
      "sending",
      "accepted",
      "rejected",
      "uncertain",
      "timeout",
      "transport",
      "interrupted",
    ]),
    http_status: http,
    checks: count,
    checked_at: instant.nullable(),
    check_outcome: z
      .enum(["accepted", "rejected", "absent", "invalid", "uncertain", "timeout", "transport"])
      .nullable(),
    check_status: http,
  })
  .refine((a) => {
    if ((a.outcome === "sending") !== (a.finished_at === null)) return false;
    if (a.finished_at && Date.parse(a.finished_at) < Date.parse(a.started_at)) return false;
    const code = a.http_status;
    if (code !== null) {
      const expected =
        code < 300
          ? "accepted"
          : code >= 400 && code < 500 && code !== 408 && code !== 429
            ? "rejected"
            : "uncertain";
      if (a.outcome !== expected) return false;
    } else if (["accepted", "rejected", "uncertain"].includes(a.outcome)) return false;
    if (!a.checks) return !a.checked_at && !a.check_outcome && a.check_status === null;
    if (
      !a.finished_at ||
      !a.checked_at ||
      Date.parse(a.checked_at) < Date.parse(a.finished_at) ||
      ["accepted", "rejected"].includes(a.outcome)
    )
      return false;
    switch (a.check_outcome) {
      case "accepted":
      case "rejected":
      case "invalid":
        return a.check_status === 200;
      case "absent":
        return a.check_status === 404;
      case "uncertain":
        return a.check_status !== null && a.check_status !== 200 && a.check_status !== 404;
      case "transport":
      case "timeout":
        return a.check_status === null;
      default:
        return false;
    }
  });

const request = z
  .strictObject({
    receiver: z.string().regex(/^[a-z0-9][a-z0-9_-]{0,31}$/),
    state: delivery,
    reason: z.string().regex(/^[a-z_]{0,64}$/),
    attempt_count: count,
    attempt_limit: z.literal(4),
    created_at: instant,
    resolved_at: instant.nullable(),
    resolvable: z.boolean(),
    resolution: z
      .strictObject({
        state: z.enum(["accepted", "rejected"]),
        actor: user,
        // Match Python str.strip(), including its treatment of U+FEFF and U+0085.
        comment: comment.refine((s) => /[^\p{White_Space}\u001c-\u001f]/u.test(s)),
        created_at: instant,
      })
      .nullable(),
    attempts: z.array(attempt).max(4),
  })
  .refine((r) => {
    const { attempts, attempt_count: n, state, resolution } = r;
    if (n !== attempts.length || r.resolvable !== (state === "unresolved" && n === r.attempt_limit))
      return false;
    if ((state === "stopped") !== !!r.reason) return false;
    let previous = r.created_at;
    for (const [i, a] of attempts.entries()) {
      if (a.number !== i + 1 || Date.parse(a.started_at) < Date.parse(previous)) return false;
      if (i < n - 1 && a.check_outcome !== "absent") return false;
      previous = a.checked_at ?? a.finished_at ?? a.started_at;
    }
    if (r.resolved_at && Date.parse(r.resolved_at) < Date.parse(previous)) return false;
    const last = attempts.at(-1);
    if (!last)
      return (
        !resolution &&
        (state === "pending" ? !r.resolved_at : state === "stopped" && !!r.resolved_at)
      );
    if (last.outcome === "sending") return state === "sending" && !resolution && !r.resolved_at;
    const answer = last.check_outcome ?? last.outcome;
    if (answer === "accepted" || answer === "rejected")
      return !resolution && state === answer && r.resolved_at === previous;
    if (resolution)
      return (
        n === r.attempt_limit &&
        resolution.state === state &&
        resolution.created_at === r.resolved_at
      );
    return state === "stopped"
      ? answer === "absent" && !!r.resolved_at
      : state === "unresolved" && !r.resolved_at;
  });

const settled = { accepted: "success", rejected: "failure", stopped: "error" } as const;

export function deploymentDetail(deploymentId: string) {
  return z
    .strictObject({
      ...fields,
      comment,
      statuses: z.array(status).min(1),
      request: request.nullable(),
    })
    .refine((row) => {
      const { statuses, request } = row;
      if (
        String(row.id) !== deploymentId ||
        !validReview(row) ||
        (!row.reviewer && row.comment !== "") ||
        (request?.state ?? null) !== row.receiver_state
      )
        return false;
      const first = statuses[0];
      if (
        !first ||
        first.source !== "server" ||
        !["waiting", "queued"].includes(first.state) ||
        first.created_at !== row.created_at ||
        statuses.at(-1)?.state !== row.state
      )
        return false;
      // Django truncates microseconds. Preserve the server's order within each millisecond.
      if (
        statuses.some(
          (s, i) => i > 0 && Date.parse(s.created_at) < Date.parse(statuses[i - 1]!.created_at),
        )
      )
        return false;
      const server = statuses.filter((s) => s.source === "server");
      if (
        !/^(?:waiting(?: queued)?|queued)(?: in_progress)?(?: success(?: inactive)?| failure| error)?$/.test(
          server.map((s) => s.state).join(" "),
        )
      )
        return false;
      const outcome = jobResult(server);
      if (
        (outcome?.environment_url ?? "") !== row.url ||
        server.some((s) => s !== outcome && s.environment_url)
      )
        return false;
      const events = statuses.filter((s) => s.source === "receiver");
      if (!request) return !events.length;
      if (
        (server.at(-1)?.state === "inactive" && request.state !== "accepted") ||
        outcome?.state !== "success" ||
        Date.parse(request.created_at) < Date.parse(outcome.created_at) ||
        events[0]?.state !== "pending" ||
        events[0].created_at !== request.created_at
      )
        return false;
      if (
        request.state === "accepted" ||
        request.state === "rejected" ||
        request.state === "stopped"
      ) {
        return (
          events.length === 2 &&
          events[1]!.state === settled[request.state] &&
          events[1]!.created_at === request.resolved_at
        );
      }
      return events.length === 1;
    });
}
export type Deployment = z.infer<ReturnType<typeof deploymentDetail>>;
