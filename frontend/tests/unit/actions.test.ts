import { expect, test } from "bun:test";
import sample from "../../../wiki/fixtures/actions.json";
import {
  consistentHistory,
  historyPage,
  policies,
  policy,
  policySummary,
} from "../../src/action-policy";
import { returnTarget, signIn } from "../../src/routes";

const clone = <T>(value: T): T => structuredClone(value);

test("shared list, revision, disabled and history examples parse", () => {
  expect(policies.parse(sample.policies).items[0]!.id).toBe(12);
  expect(policies.parse(sample.policies_empty).items).toEqual([]);
  const revision = policy.parse(sample.policy);
  expect(revision.pins.map((p) => p.kind)).toEqual([
    "local_action",
    "remote_action",
    "remote_action",
  ]);
  expect(revision.files[0]!.tree_oid).toBe("0123456789abcdef0123456789abcdef01234567");
  expect(policy.parse(sample.disabled).enabled).toBe(false);
  const page = historyPage.parse(sample.history);
  expect(consistentHistory(page, null, revision.path)).toBe(true);
});

test("list entries omit pins while revisions require them", () => {
  const withoutPins: Record<string, unknown> = clone(sample.policy);
  delete withoutPins.pins;
  expect(policy.safeParse(withoutPins).success).toBe(false);
  expect(policySummary.safeParse(withoutPins).success).toBe(true);
});

test("malformed policies are refused rather than shown partially", () => {
  const bad: ((p: any) => void)[] = [
    (p) => (p.executable = true),
    (p) => (p.path = "ci.yml"),
    (p) => (p.path = ".github/workflows/nested/ci.yml"),
    (p) => (p.source_commit = "4".repeat(39)),
    (p) => (p.approval_fingerprint = "F".repeat(64)),
    (p) => (p.files = []),
    (p) => p.files.push(clone(p.files[0])),
    (p) => (p.files[0].tree_oid = "xyz"),
    (p) => (p.triggers = ["push", "push"]),
    (p) => (p.limits = { depth: -1 }),
    (p) => (p.max_permissions = { contents: 1 }),
    (p) => (p.author = "Lab"),
    (p) => (p.pins[1].source_authority = "repository"),
    (p) => (p.pins[1].call_path = "remote:actions/other@v1"),
    (p) => (p.pins[1].resolved_ref = "v4"),
    (p) => (p.pins[0].content_sha256 = ""),
    (p) => (p.pins[0].requested_ref = ".github/actions/greet/action.yml"),
    (p) => p.pins.reverse(),
  ];
  for (const change of bad) {
    const copy = clone(sample.policy);
    change(copy);
    expect(policy.safeParse(copy).success).toBe(false);
  }
});

test("a list must be sorted by unique path with unique IDs", () => {
  const second = {
    ...clone(sample.policies.items[0]!),
    id: 13,
    path: ".github/workflows/a.yml",
  };
  expect(policies.safeParse({ items: [sample.policies.items[0], second] }).success).toBe(false);
  expect(policies.safeParse({ items: [second, sample.policies.items[0]] }).success).toBe(true);
  expect(
    policies.safeParse({
      items: [sample.policies.items[0], { ...second, id: 12, path: ".github/workflows/z.yml" }],
    }).success,
  ).toBe(false);
  expect(policies.safeParse({ items: null }).success).toBe(false);
  expect(policies.safeParse([]).success).toBe(false);
});

test("workflow paths follow SQLite ordering across Unicode planes", () => {
  const items = ["Ａ", "🌿"].map((name, index) => ({
    ...sample.policies.items[0]!,
    id: index + 1,
    path: `.github/workflows/${name}.yml`,
  }));
  expect(policies.safeParse({ items }).success).toBe(true);
  expect(policies.safeParse({ items: items.reverse() }).success).toBe(false);
});

test("local action pins follow the same Unicode order as the server", () => {
  const pins = ["Ａ", "🌿"].map((name) => {
    const path = `.github/actions/${name}/action.yml`;
    return {
      ...sample.policy.pins[0]!,
      call_path: path,
      resolved_ref: path,
      requested_ref: "./" + path,
    };
  });
  expect(policy.safeParse({ ...sample.policy, pins }).success).toBe(true);
  expect(policy.safeParse({ ...sample.policy, pins: pins.reverse() }).success).toBe(false);
});

test("history pages must match the cursor, path and newest-first order", () => {
  const page = historyPage.parse(sample.history);
  const path = page.items[0]!.path;
  expect(consistentHistory(page, 13, path)).toBe(true);
  expect(consistentHistory(page, 12, path)).toBe(false);
  expect(consistentHistory(page, null, ".github/workflows/other.yml")).toBe(false);
  expect(consistentHistory({ items: [...page.items].reverse(), next: null }, null, path)).toBe(
    false,
  );
  expect(consistentHistory({ ...page, next: 9 }, null, path)).toBe(true);
  expect(consistentHistory({ ...page, next: 12 }, null, path)).toBe(false);
  expect(consistentHistory({ items: [], next: null }, 9, path)).toBe(true);
  expect(consistentHistory({ items: [], next: 4 }, 9, path)).toBe(false);
  const sameVersion = clone(page);
  sameVersion.items[1]!.version = sameVersion.items[0]!.version;
  expect(consistentHistory(sameVersion, null, path)).toBe(false);
  expect(historyPage.safeParse({ items: page.items }).success).toBe(false);
});

test("sign-in keeps Actions routes and history cursors only for valid IDs", () => {
  for (const path of ["/repos/7/actions", "/repos/7/actions/12", "/repos/7/actions/12?before=9"])
    expect(returnTarget("?next=" + encodeURIComponent(path))).toBe(path);
  for (const path of ["/repos/7/actions/0", "/repos/7/actions/x", "/repos/7/actions/12/history"])
    expect(returnTarget("?next=" + encodeURIComponent(path))).toBe("/");
  expect(signIn({ pathname: "/repos/7/actions/12", search: "?before=9" })).toBe(
    "/login?next=" + encodeURIComponent("/repos/7/actions/12?before=9"),
  );
});
