import { expect, test } from "bun:test";
import a from "../../../wiki/fixtures/actions.json";
import { runDetail } from "../../src/action-runs";
import { reviewGroups, reviewReceipt, validComment } from "../../src/action-reviews";
const run = runDetail.parse(a.run);
const items = run.latest_attempt!.jobs.slice(2).map((job, i) => {
  job.reason = "environment_pending";
  return {
    id: 5 + i,
    environment: "Production",
    job_name: job.name,
    job_id: job.job_id,
    matrix_key: job.matrix_key,
    wait_timer_ends_at: null,
    expires_at: "2099-01-01T12:00:00Z",
    current_user_can_approve: true,
  };
});
const list = { run_id: 51, attempt: 2, items };
const first = items[0]!,
  second = items[1]!;
test("each listed gate must match a distinct waiting job on the current attempt", () => {
  expect(reviewGroups(run, list)?.[0]?.gates).toEqual(items);
  expect(reviewGroups(run, { ...list, attempt: 1 })).toBeNull();
  expect(reviewGroups(run, { ...list, run_id: 52 })).toBeNull();
  for (const change of [
    { job_name: "other" },
    { job_id: "other" },
    { matrix_key: "other" },
    { environment: "a,b" },
    { ...second, id: 5 },
  ]) {
    expect(reviewGroups(run, { ...list, items: [{ ...first, ...change }, second] })).toBeNull();
  }
  expect(
    reviewGroups(run, { ...list, items: [first, { ...second, environment: "production" }] }),
  ).toHaveLength(1);
  expect(
    reviewGroups(run, { ...list, items: [first, { ...second, environment: "other" }] }),
  ).toHaveLength(2);
});
test("receipt must match original attempt, gates, matrix cells and decision", () => {
  const schema = reviewReceipt({
    ...reviewGroups(run, list)![0]!,
    state: "approved",
    request_id: "id",
    comment: "",
  });
  const row = { ...first, status: "approved" },
    other = { ...second, status: "expired" };
  const receipt = { ...list, items: [row, other] };
  for (const status of [
    "approved",
    "expired",
    "invalidated",
    "cancelled",
    "failed",
    "succeeded",
    "skipped",
  ]) {
    expect(schema.safeParse({ ...receipt, items: [other, { ...row, status }] }).success).toBe(true);
  }
  for (const change of [
    { run_id: 50 },
    { attempt: 3 },
    { items: [row] },
    { items: [row, row] },
    { items: [row, other, { ...row, id: 99 }] },
  ]) {
    expect(schema.safeParse({ ...receipt, ...change }).success).toBe(false);
  }
  for (const change of [
    { id: 9 },
    { environment: "other" },
    { job_id: "other" },
    { matrix_key: "other" },
    { status: "rejected" },
    { status: "waiting" },
    { status: "anything" },
  ]) {
    expect(schema.safeParse({ ...receipt, items: [{ ...row, ...change }, other] }).success).toBe(
      false,
    );
  }
});
test("comments follow the server's Unicode code point limit", () => {
  expect(validComment("😀".repeat(1000))).toBe(true);
  for (const bad of ["😀".repeat(1001), "\0", "\ud800"]) expect(validComment(bad)).toBe(false);
});
