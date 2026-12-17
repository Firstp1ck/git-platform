import { expect, test } from "bun:test";
import { returnTarget } from "../../src/routes";
import { assetReceipt, matching, type ReleasePage } from "../../src/action-promote";

test("sign-in returns only to promotion routes with exact positive IDs", () => {
  const target = (id: string) => "/repos/7/actions/runs/51/artifacts/" + id + "/promote";
  const back = (path: string) => returnTarget("?next=" + encodeURIComponent(path));
  expect(back(target("8"))).toBe(target("8"));
  for (const id of ["0", "01", "9007199254740993", "../8"]) expect(back(target(id))).toBe("/");
});

test("only a single positive safe integer asset ID confirms publication", () => {
  expect(assetReceipt.parse({ id: 3 })).toEqual({ id: 3 });
  for (const reply of [
    null,
    {},
    { id: true },
    { id: "3" },
    { id: 0 },
    { id: -1 },
    { id: 1.1 },
    { id: 2 ** 53 },
    { id: 1, other: 2 },
  ])
    expect(assetReceipt.safeParse(reply).success).toBe(false);
});

test("release pages must move backwards and match the tested commit, not the tag object", () => {
  const item: ReleasePage["items"][number] = {
    id: 7,
    title: "Build",
    author: "lab",
    created_at: "2026-01-01",
    source: { kind: "tag", name: "v1", oid: "a".repeat(40), commit: "b".repeat(40) },
  };
  const page = { items: [item], next: 7 };
  expect(matching(page, null, item.source.oid)).toEqual([]);
  expect(matching(page, 8, item.source.commit)).toEqual([item]);
  expect(matching(page, 7, item.source.commit)).toBeUndefined();
  expect(matching({ ...page, next: 8 }, null, item.source.commit)).toBeUndefined();
  expect(matching({ ...page, items: [item, item] }, null, item.source.commit)).toBeUndefined();
});
