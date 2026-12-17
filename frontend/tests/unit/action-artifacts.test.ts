import { expect, test } from "bun:test";
import { runArtifacts } from "../../src/action-artifacts";
import actions from "../../../wiki/fixtures/actions.json" with { type: "json" };

const row = {
  id: 3,
  name: "résultat 🧪",
  size: 1,
  sha256: "a".repeat(64),
  attempt_number: 2,
  job: "deploy/build",
  job_status: "succeeded" as const,
  expires_at: "2027-01-01T00:00:00.123Z",
  expired: false,
  promotable: false,
};
const older = { ...row, id: 4, attempt_number: 1 };

test("promotion requires a release filename even for a successful upload", () => {
  const { items } = runArtifacts.parse(actions.artifacts);
  expect(actions.artifacts.items).toEqual(items);
  const upload = items.find((item) => item.name === "dist+linux")!;
  expect(upload.promotable).toBe(false);
  expect(runArtifacts.safeParse({ items: [{ ...upload, promotable: true }] }).success).toBe(false);
});

test("the run list accepts reused outputs, Unicode names and the full size range", () => {
  const items = [
    row,
    {
      ...row,
      id: 2,
      name: "📦".repeat(120),
      size: 8 * 1024 * 1024,
      expires_at: "2027-01-01T00:00:00+00:00",
    },
    older,
  ];
  expect(runArtifacts.parse({ items })).toEqual({ items });
  expect(runArtifacts.parse({ items: [] })).toEqual({ items: [] });
});

test("one bad artifact rejects the whole listing", () => {
  for (const patch of [
    { id: 0 },
    { id: Number.MAX_SAFE_INTEGER + 1 },
    { size: 0 },
    { size: 8388609 },
    { size: 1.1 },
    { name: "" },
    { name: " a" },
    { name: "a\u0085" },
    { name: "a/b" },
    { name: "a\\b" },
    { name: "a\u007f" },
    { name: "a\ud800" },
    { name: "📦".repeat(121) },
    { sha256: "F".repeat(64) },
    { sha256: "a".repeat(63) },
    { attempt_number: 0 },
    { job: "a//b" },
    { job_status: "success" },
    { expires_at: "2027-02-29T01:00:00Z" },
    { expires_at: "2027-01-01" },
    { expires_at: "2027-01-01T00:00:00" },
    { expired: 1 },
    { promotable: "false" },
    { expired: true, promotable: true },
    { job_status: "failed", promotable: true },
    { extra: "hidden" },
  ])
    expect(runArtifacts.safeParse({ items: [row, { ...older, ...patch }] }).success).toBe(false);
  for (const key of Object.keys(row)) {
    const partial = Object.fromEntries(Object.entries(row).filter(([field]) => field !== key));
    expect(runArtifacts.safeParse({ items: [partial] }).success).toBe(false);
  }
});

test("IDs are unique across attempts and rows descend by attempt then ID", () => {
  for (const items of [
    [older, row],
    [row, { ...row, id: 5 }],
    [row, { ...older, id: 3 }],
  ])
    expect(runArtifacts.safeParse({ items }).success).toBe(false);
  expect(runArtifacts.safeParse({ items: [row], next: 1 }).success).toBe(false);
});
