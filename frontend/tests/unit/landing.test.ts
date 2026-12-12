import { expect, test } from "bun:test";
import {
  attempt,
  attempts,
  matchesReceipt,
  newerStatus,
  checks,
  decisions,
  policies,
  review,
} from "../../src/landing";
import sample from "../../../docs/fixtures/landing.json";
import { pull } from "../../src/api";
import { project, targets } from "../../src/discovery";

test("PR lifecycle is optional on legacy pulls and distinct from issue and board state", () => {
  expect<unknown>(pull.parse(sample.legacy_pull)).toEqual(sample.legacy_pull);
  expect<unknown>(pull.parse(sample.pull)).toEqual(sample.pull);
  expect<unknown>(project.parse(sample.project_lifecycle)).toEqual(sample.project_lifecycle);
  expect<unknown>(targets.parse(sample.project_targets_lifecycle)).toEqual(
    sample.project_targets_lifecycle,
  );
  expect(
    targets.safeParse({ items: [{ ...sample.issue_targets_lifecycle.items[0], state: "merged" }] })
      .success,
  ).toBe(false);
});

test("review permissions, full SHA-1 pairs and recognized blockers are mandatory", () => {
  for (const summary of [
    sample.review,
    sample.blocked,
    sample.missing_source,
    sample.closed,
    sample.reviewer,
  ])
    expect<unknown>(review.parse(summary)).toEqual(summary);
  for (const wrong of [
    { can_manage: undefined },
    { can_decide: undefined },
    { can_report: undefined },
    { blockers: ["new_restriction"] },
    { revision: { ...sample.review.revision, head_oid: "7".repeat(41) } },
  ])
    expect(review.safeParse({ ...sample.review, ...wrong }).success).toBe(false);
  expect<unknown>(policies.parse(sample.policies)).toEqual(sample.policies);
  expect<unknown>(decisions.parse(sample.withdrawal)).toEqual(sample.withdrawal);
  expect<unknown>(checks.parse(sample.checks)).toEqual(sample.checks);
});
test("an attempt list or receipt cannot stand in for verified evidence", () => {
  expect<unknown>(attempts.parse(sample.attempts)).toEqual(sample.attempts);
  for (const item of [sample.accepted, sample.attempts.items[0]])
    expect(attempt.safeParse(item).success).toBe(false);
  for (const item of [
    sample.merge,
    sample.squash,
    sample.waiting,
    sample.recovery,
    sample.unverifiable,
    sample.stale,
  ])
    expect<unknown>(attempt.parse(item)).toEqual(item);
});

test("only the submitted pair, method and ordered parents can verify a receipt", () => {
  const merged = attempt.parse(sample.merge);
  const receipt = {
    id: merged.id,
    queued: merged.queued,
    payload: {
      generation: String(merged.generation),
      method: merged.method,
      base_oid: merged.base_oid,
      head_oid: merged.head_oid,
    },
  };
  expect(matchesReceipt(merged, merged.number, receipt)).toBe(true);
  for (const mismatch of [
    { generation: merged.generation + 1 },
    { method: "squash" as const },
    { queued: !merged.queued },
    { base_oid: "0".repeat(40) },
    { head_oid: "0".repeat(40) },
  ]) {
    expect(matchesReceipt({ ...merged, ...mismatch }, merged.number, receipt)).toBe(false);
  }
  for (const result of [null, { ...merged.result, parents: [merged.head_oid, merged.base_oid] }]) {
    expect(attempt.safeParse({ ...merged, result }).success).toBe(false);
  }
  expect(attempt.safeParse({ ...merged, method: "squash" }).success).toBe(false);
  const waiting = attempt.parse({ ...merged, status: "waiting", result: null });
  expect(newerStatus(waiting, merged)).toEqual(merged);
  expect(newerStatus(merged, waiting)).toEqual(merged);
});
