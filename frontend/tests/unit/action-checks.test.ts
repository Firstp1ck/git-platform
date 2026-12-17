import { expect, test } from "bun:test";
import s from "../../../wiki/fixtures/landing.json";
import { actionChecks, matchesReview } from "../../src/action-checks";
import { review } from "../../src/landing";

const cell = { matrix_key: "", status: "succeeded", conclusion: "success" };
const job = {
  path: ".github/workflows/ci.yml",
  job: "call/lint",
  status: "success",
  reason: "",
  run_id: 23,
  attempt_number: 1,
  cells: [cell],
};
const missing = {
  ...job,
  run_id: null,
  attempt_number: null,
  cells: [],
  status: "missing",
  reason: "no_run_for_revision",
};
const snapshot = { generation: 2, revision: s.review.revision, items: [job], queue: null };
const candidate = {
  attempt_id: 23,
  commit: "b".repeat(40),
  ref: "refs/heads/gh-readonly-queue/main/pr-42-" + s.waiting.head_oid,
  items: [{ ...missing, status: "pending", reason: "event_pending" }],
};
const summary = review.parse({ ...s.review, attempt: s.waiting });

test("server verdict survives successful cells, empty keys and unfinished conclusions", () => {
  for (const row of [
    job,
    missing,
    { ...missing, status: "disabled", reason: "workflow_disabled" },
    { ...job, status: "stale", reason: "policy_changed" },
    { ...job, status: "failure", reason: "unverified" },
    {
      ...job,
      status: "pending",
      reason: "queued",
      cells: [{ matrix_key: "", status: "waiting", conclusion: "" }],
    },
    {
      ...job,
      status: "skipped",
      reason: "condition_false",
      cells: [{ ...cell, status: "skipped", conclusion: "skipped" }],
    },
    { ...job, status: "cancelled", reason: "attempt_cancelled", cells: [] },
    { ...job, status: "missing", reason: "job_not_planned", cells: [] },
  ])
    expect(actionChecks.safeParse({ ...snapshot, items: [row] }).success).toBe(true);
});

test("malformed evidence cannot become a pass or an empty rule", () => {
  for (const change of [
    { items: null },
    { items: undefined },
    { queue: undefined },
    { items: [job, job] },
    { queue: { ...candidate, commit: "bad" } },
    { queue: { ...candidate, items: [] } },
    { queue: { ...candidate, items: [missing] } },
    { revision: null },
    ...[
      { run_id: null },
      { attempt_number: 0 },
      { attempt_number: null },
      { status: "succeeded" },
      { path: "ci.yml" },
      { job: "call//test" },
      { reason: "unverified" },
      { cells: [] },
      { cells: [cell, cell] },
      { cells: [{ ...cell, status: "failed" }] },
      { cells: [{ ...cell, conclusion: "failure" }] },
      { cells: [{ ...cell, matrix_key: null }] },
      { cells: [{ ...cell, conclusion: null }] },
      { ...missing, status: "pending", reason: "event_pending" },
    ].map((change) => ({ items: [{ ...job, ...change }] })),
  ])
    expect(actionChecks.safeParse({ ...snapshot, ...change }).success).toBe(false);
});

test("generation and all three comparison IDs must match, including no comparison", () => {
  const data = actionChecks.parse(snapshot);
  expect(matchesReview(data, summary, 42)).toBe(true);
  expect(matchesReview(data, { ...summary, generation: 3 }, 42)).toBe(false);
  for (const key of ["head_oid", "base_oid", "merge_base_oid"]) {
    const revision = { ...snapshot.revision, [key]: "a".repeat(40) };
    expect(matchesReview(data, { ...summary, revision }, 42)).toBe(false);
  }
  const none = actionChecks.parse({
    ...snapshot,
    revision: null,
    items: [{ ...missing, reason: "comparison_unavailable" }],
  });
  expect(matchesReview(none, summary, 42)).toBe(false);
  expect(matchesReview(data, { ...summary, revision: null }, 42)).toBe(false);
  expect(matchesReview(none, { ...summary, revision: null }, 42)).toBe(true);
});

test("a candidate belongs only to its waiting queued pull, generation, tips and logical ref", () => {
  const data = actionChecks.parse({ ...snapshot, queue: candidate });
  expect(matchesReview(data, summary, 42)).toBe(true);
  expect(matchesReview(data, summary, 41)).toBe(false);
  expect(matchesReview(data, review.parse(s.review), 42)).toBe(false);
  expect(
    matchesReview(
      { ...data, queue: { ...candidate, ref: "refs/heads/main", items: data.items } },
      summary,
      42,
    ),
  ).toBe(false);
  for (const change of [
    { id: 22 },
    { number: 41 },
    { queued: false },
    { status: "publishing" },
    { generation: 3 },
    { head_oid: "a".repeat(40) },
    { base_oid: "a".repeat(40) },
  ]) {
    const other = review.parse({ ...s.review, attempt: { ...s.waiting, ...change } });
    expect(matchesReview(data, other, 42)).toBe(false);
  }
});

test("the read contract splits required jobs at LF only", () => {
  const parse = (path: string) =>
    actionChecks.safeParse({ ...snapshot, items: [{ ...job, path }] }).success;
  expect(parse(".github/workflows/c\ri.yml")).toBe(true);
  expect(parse(".github/workflows/c\ni.yml")).toBe(false);
  expect(parse(".github/workflows/c\0i.yml")).toBe(false);
});
