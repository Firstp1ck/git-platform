import { expect, test } from "bun:test";
import { deploymentPage, deploymentDetail, jobResult } from "../../src/action-deployments";
import { returnTarget } from "../../src/routes";

const now = "2026-12-16T11:24:12.200Z";
const row = {
  id: 23,
  environment: "Prod",
  revision: 41,
  run_id: 76,
  attempt_number: 2,
  job_id: 12,
  job: "deploy",
  matrix_key: "",
  sha: "a".repeat(40),
  ref: "",
  actor: "alex",
  reviewer: null,
  decided_at: null,
  url: "",
  digest: "f".repeat(64),
  created_at: now,
  state: "queued",
  receiver_state: null,
};
const status = {
  state: "queued",
  source: "server",
  description: "",
  created_at: now,
  environment_url: "",
  log_url: "",
};
const detail = { ...row, statuses: [status], comment: "", request: null };
const schema = deploymentDetail("23");
const valid = (data: unknown) => schema.safeParse(data).success;

test("deployment return targets preserve scope and reject ambiguous filters and rounded IDs", () => {
  const path = "/repos/7/actions/deployments";
  const target = (suffix: string) => returnTarget("?next=" + encodeURIComponent(path + suffix));
  for (const suffix of ["", "/23?environment=Prod&before=24", "?before=25"])
    expect(target(suffix)).toBe(path + suffix);
  for (const suffix of [
    "/0",
    "/01",
    "/9007199254740992",
    "?before=0",
    "?before=2&before=3",
    "?environment=",
    "?environment=a&environment=b",
    "?other=1",
  ])
    expect(target(suffix)).toBe("/");
});
test("the environment, page boundary, order and next cursor must all match", () => {
  const page = deploymentPage("25", "PROD");
  const older = { ...row, id: 20 };
  expect(page.safeParse({ items: [row, older], next: 20 }).success).toBe(true);
  for (const items of [
    [row, row],
    [older, row],
    [{ ...row, id: 25 }],
    [{ ...row, environment: "qa" }],
    [{ ...row, sha: "bad" }],
    [{ ...row, state: "running" }],
  ])
    expect(page.safeParse({ items, next: null }).success).toBe(false);
  expect(page.safeParse({ items: [row], next: 21 }).success).toBe(false);
  expect(page.safeParse({ items: [], next: 20 }).success).toBe(false);
});

test("status order survives ties and the job's own reports never decide its outcome", () => {
  const success = { ...status, state: "success" };
  const report = { ...status, state: "failure", source: "job" };
  const inactive = { ...status, state: "inactive" };
  const record = { ...detail, state: "inactive", statuses: [status, success, report, inactive] };
  expect(jobResult(schema.parse(record).statuses)?.state).toBe("success");
  expect(valid({ ...detail, statuses: [{ ...status, state: "waiting" }], state: "waiting" })).toBe(
    true,
  );
  expect(
    valid({
      ...detail,
      state: "failure",
      statuses: [
        { ...status, state: "waiting" },
        { ...status, state: "failure", description: "environment_rejected" },
      ],
    }),
  ).toBe(true);
  for (const change of [
    { id: 12 },
    { request: undefined },
    { reviewer: "lab" },
    { statuses: [] },
    { statuses: [status, { ...status, source: "other" }] },
    { statuses: [status, success] },
    { statuses: [status, { ...report, created_at: "2025-01-01T00:00:00Z" }, status] },
    { statuses: [status, { ...status, state: "pending", source: "receiver" }] },
  ])
    expect(valid({ ...detail, ...change })).toBe(false);
});

const attempt = {
  number: 1,
  started_at: now,
  finished_at: now,
  outcome: "timeout",
  http_status: null,
  checks: 0,
  checked_at: null,
  check_outcome: null,
  check_status: null,
};
const request = {
  receiver: "west",
  state: "unresolved",
  reason: "",
  attempt_count: 1,
  attempt_limit: 4,
  created_at: now,
  resolved_at: null,
  resolvable: false,
  resolution: null,
  attempts: [attempt],
};
const pending = {
  ...detail,
  state: "pending",
  receiver_state: "unresolved",
  request,
  statuses: [
    status,
    { ...status, state: "success" },
    { ...status, state: "pending", source: "receiver" },
  ],
};

test("delivery must agree with attempts, checks, outcome and administrator resolution", () => {
  expect(valid(pending)).toBe(true);
  for (const change of [
    { attempt_count: 0 },
    { resolvable: true },
    { attempts: [{ ...attempt, number: 2 }] },
    { attempts: [{ ...attempt, http_status: 202 }] },
    { attempts: [{ ...attempt, outcome: "unknown" }] },
    { attempts: [{ ...attempt, checks: 1 }] },
    { attempts: [{ ...attempt, finished_at: null }] },
  ])
    expect(valid({ ...pending, request: { ...request, ...change } })).toBe(false);
  const attempts = [1, 2, 3, 4].map((number) => ({
    ...attempt,
    number,
    checks: 2,
    checked_at: now,
    check_outcome: "absent",
    check_status: 404,
  }));
  const exhausted = { ...request, attempts, attempt_count: 4, resolvable: true };
  expect(valid({ ...pending, request: exhausted })).toBe(true);
  const resolution = {
    actor: "lab",
    state: "rejected",
    comment: "Checked with operator",
    created_at: now,
  };
  const rejected = {
    ...pending,
    state: "failure",
    receiver_state: "rejected",
    statuses: [...pending.statuses, { ...status, state: "failure", source: "receiver" }],
    request: { ...exhausted, state: "rejected", resolved_at: now, resolvable: false, resolution },
  };
  expect(valid(rejected)).toBe(true);
  const resolutionWith = (comment: string) =>
    valid({
      ...rejected,
      request: { ...rejected.request, resolution: { ...resolution, comment } },
    });
  expect(resolutionWith("\ufeff")).toBe(true);
  expect(resolutionWith("\u0085")).toBe(false);
  for (const change of [
    { resolution: null },
    { resolution: { ...resolution, state: "accepted" } },
    { resolution: { ...resolution, comment: "" } },
    { resolved_at: null },
  ])
    expect(valid({ ...rejected, request: { ...rejected.request, ...change } })).toBe(false);
  const ledger = {
    ...attempt,
    checks: 1,
    checked_at: now,
    check_outcome: "rejected",
    check_status: 200,
  };
  expect(
    valid({
      ...rejected,
      request: { ...request, state: "rejected", resolved_at: now, attempts: [ledger] },
    }),
  ).toBe(true);
  expect(
    valid({
      ...rejected,
      request: {
        ...request,
        state: "rejected",
        resolved_at: now,
        attempts: [{ ...ledger, check_status: 404 }],
      },
    }),
  ).toBe(false);
});

test("pending, sending, stopped and directly accepted requests match the recorded events", () => {
  const unsent = { ...request, attempt_count: 0, attempts: [], state: "pending" };
  expect(valid({ ...pending, receiver_state: "pending", request: unsent })).toBe(true);
  expect(
    valid({
      ...pending,
      receiver_state: "sending",
      request: {
        ...request,
        state: "sending",
        attempts: [{ ...attempt, outcome: "sending", finished_at: null }],
      },
    }),
  ).toBe(true);
  const stopped = { ...unsent, state: "stopped", reason: "environment_changed", resolved_at: now };
  expect(
    valid({
      ...pending,
      state: "error",
      receiver_state: "stopped",
      request: stopped,
      statuses: [...pending.statuses, { ...status, state: "error", source: "receiver" }],
    }),
  ).toBe(true);
  const accepted = {
    ...request,
    state: "accepted",
    resolved_at: now,
    attempts: [{ ...attempt, outcome: "accepted", http_status: 202 }],
  };
  const inactive = {
    ...pending,
    state: "inactive",
    receiver_state: "accepted",
    request: accepted,
    statuses: [
      ...pending.statuses,
      { ...status, state: "success", source: "receiver" },
      { ...status, state: "inactive" },
    ],
  };
  expect(valid(inactive)).toBe(true);
  expect(
    valid({
      ...inactive,
      request: { ...accepted, attempts: [{ ...attempt, outcome: "accepted", http_status: 409 }] },
    }),
  ).toBe(false);
});
