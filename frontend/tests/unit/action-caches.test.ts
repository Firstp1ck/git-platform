import { expect, test } from "bun:test";
import { cachePage, cacheUsage, deletionReceipt } from "../../src/action-caches";
import { returnTarget } from "../../src/routes";
import examples from "../../../wiki/fixtures/actions.json" with { type: "json" };

test("Django cache examples match the web and CLI contracts", () => {
  const page = cachePage(null).parse(examples.cache_list);
  expect(page).toEqual(examples.cache_list);
  expect(cacheUsage.parse(examples.cache_usage)).toEqual(examples.cache_usage);
  const entry = page.items[0]!;
  expect(entry.protected).toBe(true);
  expect(deletionReceipt(entry.id).parse(examples.cache_deleted)).toEqual(examples.cache_deleted);
  expect(deletionReceipt(entry.id + 1).safeParse(examples.cache_deleted).success).toBe(false);
});

const item = {
  id: 5,
  size: 128,
  key: "   ",
  scope: "refs/pull/51/merge",
  version: "a".repeat(64),
  finalized_at: "2026-03-01T00:00:00Z",
  used_at: "2026-03-02T00:00:00.123Z",
  protected_until: "2026-03-02T00:10:00.123Z",
  expires_at: "2026-03-09T00:00:00.123Z",
  protected: true,
  expired: false,
};
const page = cachePage("6");
test("cache pages validate the whole descending window and its continuation", () => {
  const older = { ...item, id: 4, key: "new" };
  expect(page.parse({ items: [item, older], next: 4 }).next).toBe(4);
  for (const data of [
    { items: [older, item], next: null },
    { items: [item, item], next: 5 },
    { items: [item], next: 4 },
    { items: [], next: 4 },
    { items: [item], next: "5" },
    { items: [item], next: null, token: "hidden" },
  ])
    expect(page.safeParse(data).success).toBe(false);
  for (const change of [
    { id: 6 },
    { id: 0 },
    { id: true },
    { id: 4.5 },
    { key: "" },
    { key: "a,b" },
    { key: "🦀".repeat(513) },
    { scope: "refs/heads/" },
    { scope: "refs/pull/0/merge" },
    { version: "ABC" },
    { size: 0 },
    { size: 67108865 },
    { expired: true },
    { protected: 0 },
    { expires_at: "2026-02-31T00:00:00Z" },
    { protected_until: item.expires_at },
    { finalized_at: item.expires_at },
    { path: "hidden" },
  ]) {
    expect(page.safeParse({ items: [item, { ...older, ...change }], next: null }).success).toBe(
      false,
    );
  }
});
test("reservations use the effective file limit even if existing entries exceed a new budget", () => {
  const totals = {
    stored_count: 1,
    stored_bytes: 3000,
    reserved_count: 2,
    reserved_bytes: 4096,
    entry_limit_bytes: 2048,
    repository_limit_bytes: 2048,
    repository_limit_entries: 512,
    installation_limit_bytes: 4096,
  };
  expect(cacheUsage.parse(totals)).toEqual(totals);
  for (const change of [
    { stored_count: 0 },
    { stored_bytes: -1 },
    { reserved_count: "2" },
    { reserved_bytes: 2 },
    { entry_limit_bytes: 4096 },
    { installation_limit_bytes: 0 },
    { installation_limit_bytes: 2 ** 42 + 1 },
    { repository_limit_bytes: 2 ** 40 + 1 },
    { repository_limit_entries: 513 },
    { repository_limit_entries: 2 },
    { stored_bytes: Number.MAX_SAFE_INTEGER + 1 },
    { token: "hidden" },
  ])
    expect(cacheUsage.safeParse({ ...totals, ...change }).success).toBe(false);
});
test("only the exact integer cache ID confirms deletion", () => {
  const receipt = deletionReceipt(5);
  expect(receipt.parse({ id: 5 })).toEqual({ id: 5 });
  for (const value of [null, { id: 6 }, { id: "5" }, { id: true }, { id: 5, token: "hidden" }])
    expect(receipt.safeParse(value).success).toBe(false);
});
test("sign-in returns to a cache page with a single safe cursor", () => {
  const path = "/repos/7/actions/caches";
  const target = (suffix: string) => returnTarget("?next=" + encodeURIComponent(path + suffix));
  expect(target("?before=9")).toBe(path + "?before=9");
  for (const query of [
    "?before=0",
    "?before=01",
    "?before=9007199254740992",
    "?before=4&before=2",
    "?key=secret",
  ])
    expect(target(query)).toBe("/");
});
