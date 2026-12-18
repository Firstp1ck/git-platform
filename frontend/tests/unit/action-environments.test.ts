import { expect, test } from "bun:test";
import {
  draftFor,
  environmentDetail,
  environmentList,
  problem,
  receipt,
  save,
  type Environment,
} from "../../src/action-environments";
import { returnTarget } from "../../src/routes";

const row: Environment = {
  name: "Production",
  version: 12,
  reviewers: ["", "", "alex", "lab"],
  wait_timer: 43200,
  branch_policy: "selected",
  patterns: ["branch:main", "tag:v*"],
  receiver: "builds",
  updated_by: "lab",
  updated_at: "2026-03-02T10:20:00.123Z",
};
const valid = (...items: unknown[]) => environmentList.safeParse({ items }).success;

test("return routes retain the repository ID and drop untrusted query fields", () => {
  const path = "/repos/7/actions/environments";
  expect(returnTarget("?next=" + encodeURIComponent(path + "?value=hidden"))).toBe(path);
  for (const id of ["0", "01", "9007199254740992", ".."])
    expect(returnTarget("?next=/repos/" + id + "/actions/environments")).toBe("/");
});

test("list and detail require the full server representation and Unicode order", () => {
  const first = {
    ...row,
    name: "alpha",
    version: 1,
    patterns: ["branch:\ue000", "branch:🦀"],
    receiver: null,
    updated_at: "2026-03-02T10:20:00+00:00",
  };
  expect(valid(first, row)).toBe(true);
  expect(valid(row, first)).toBe(false);
  expect(valid(row, { ...row, name: "production" })).toBe(false);
  expect(environmentDetail(row).safeParse({ ...row }).success).toBe(true);
  for (const change of [
    { version: 13 },
    { name: "production" },
    { receiver: null },
    { wait_timer: 0 },
    { patterns: ["tag:x"] },
    { reviewers: ["alex"] },
    { updated_by: "sam" },
  ])
    expect(environmentDetail(row).safeParse({ ...row, ...change }).success).toBe(false);
  for (const change of [
    { version: 0 },
    { version: 1.5 },
    { version: 2 ** 53 },
    { name: "..." },
    { reviewers: ["alex", ""] },
    { reviewers: ["lab", "alex"] },
    { reviewers: ["alex", "alex"] },
    { reviewers: ["Lab"] },
    { reviewers: Array(7).fill("") },
    { wait_timer: 43201 },
    { wait_timer: -1 },
    { receiver: "" },
    { receiver: "Builds" },
    { branch_policy: "protected" },
    { patterns: [] },
    { patterns: ["tag:a", "tag:a"] },
    { patterns: ["tag:v", "branch:x"] },
    { updated_at: "2026-02-30T00:00:00Z" },
    { updated_by: "A" },
    { value: "hidden" },
  ])
    expect(valid({ ...row, ...change })).toBe(false);
});

test("edits preserve the saved receiver unless explicitly rebound or cleared", () => {
  const draft = draftFor(row);
  expect(problem(draft, [row])).toContain("missing");
  draft.reviewers = "alex,lab";
  expect(problem(draft, [row])).toBeNull();
  expect(problem(draft, [{ ...row, version: 33 }])).toContain("out of date");
  expect(save(draft)).toEqual({
    name: "Production",
    version: 12,
    rules: {
      reviewers: "alex,lab",
      wait_timer: "43200",
      branch_policy: "selected",
      patterns: "branch:main\ntag:v*",
    },
  });
  expect(save({ ...draft, binding: "choose" }).rules?.receiver).toBe("builds");
  expect(save({ ...draft, binding: "clear" }).rules?.receiver).toBe("");
  expect(save({ ...draft, policy: "all" }).rules?.patterns).toBe("");
});

test("create validates names, timer, reviewer and glob boundaries before review", () => {
  const draft = {
    ...draftFor(null),
    name: "A".repeat(255),
    reviewers: "a,b,c,d,e,f",
    binding: "choose" as const,
    destination: "x".repeat(32),
    policy: "selected" as const,
    patterns: "branch:" + "🦀".repeat(255),
  };
  expect(problem(draft, [])).toBeNull();
  expect(save(draft).version).toBe(0);
  expect(problem({ ...draft, name: "PRODUCTION" }, [row])).toContain("exists");
  for (const change of [
    { name: ".." },
    { name: "x".repeat(256) },
    { timer: "01" },
    { timer: "43201" },
    { timer: "-1" },
    { reviewers: "a,a" },
    { reviewers: "a,b,c,d,e,f,g" },
    { reviewers: "a," },
    { reviewers: "a, b" },
    { destination: "" },
    { destination: "A" },
    { destination: "x".repeat(33) },
  ])
    expect(problem({ ...draft, ...change }, [])).not.toBeNull();
  const lines = Array.from({ length: 50 }, (_, i) => "tag:v" + i).join("\n");
  expect(problem({ ...draft, patterns: lines }, [])).toBeNull();
  for (const patterns of [
    lines + "\ntag:v51",
    "",
    "tag:",
    "main",
    "branch:a\\b",
    "branch:[xy]",
    "tag:a\r",
    "tag:\ud800",
    "tag:v\ntag:v",
    draft.patterns + "a",
    "tag:v\n",
  ])
    expect(problem({ ...draft, patterns }, [])).not.toBeNull();
});

test("only the original spelling and a newer safe version or explicit deletion confirm a write", () => {
  const change = save(draftFor(row));
  const saved = receipt(change);
  expect(saved.safeParse({ name: row.name, version: 100 }).success).toBe(true);
  for (const version of [1, 12, 2 ** 53, "13"])
    expect(saved.safeParse({ name: row.name, version }).success).toBe(false);
  expect(saved.safeParse({ name: "production", version: 13 }).success).toBe(false);
  const removed = receipt({ ...change, rules: null });
  expect(removed.safeParse({ name: row.name, deleted: true }).success).toBe(true);
  expect(removed.safeParse({ name: row.name, version: 13 }).success).toBe(false);
});
