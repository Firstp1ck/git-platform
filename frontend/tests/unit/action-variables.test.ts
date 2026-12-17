import { expect, test } from "bun:test";
import {
  decode,
  problem,
  receipt,
  validEnvironment,
  validName,
  validValue,
  variableDetail,
  variableList,
} from "../../src/action-variables";
import { returnTarget } from "../../src/routes";

const base = { name: "TARGET", size: 6, updated_by: "lab", updated_at: "2026-01-01T00:00:00.001Z" };
const item = { ...base, version: 8 };
const env = { environment: "Production", version: 8 };
const value = " β\r\n ";
const draft = { name: "TARGET", text: value, escaped: false, version: 8, original: item };

test("the return path retains only the safe repository ID and Variables route", () => {
  const path = "/repos/7/actions/variables";
  expect(returnTarget("?next=" + encodeURIComponent(path + "?value=ignored"))).toBe(path);
  for (const id of ["0", "01", "9007199254740992", ".."])
    expect(returnTarget("?next=/repos/" + id + "/actions/variables")).toBe("/");
});

test("path segments and exact UTF-8 limits", () => {
  expect(validEnvironment(".Prod_1-")).toBe(true);
  expect(validEnvironment("a".repeat(255))).toBe(true);
  for (const name of ["", "...", "..", ".", "../a", "%2f", "a b", "ä", "a".repeat(256)])
    expect(validEnvironment(name)).toBe(false);
  expect(validName("_" + "x".repeat(127))).toBe(true);
  for (const name of ["", "9_A", "..", "github_", "GitHub_ABC", "ı", "name\n", "a".repeat(129)])
    expect(validName(name)).toBe(false);
  expect(validValue("🦀".repeat(12288))).toBe(true);
  for (const text of ["", "\0", "\ud800", "x\udc00", "🦀".repeat(12288) + "x"])
    expect(validValue(text)).toBe(false);
  expect(decode({ ...draft, escaped: true, text: JSON.stringify(value) })).toBe(value);
  for (const text of ["[]", "false", '"unterminated'])
    expect(decode({ ...draft, escaped: true, text })).toBeNull();
});

test("metadata rejects duplicates, values, invalid revisions, impossible dates and mixed scopes", () => {
  const repo = variableList(null);
  expect(repo.parse({ items: [] }).items).toEqual([]);
  const later = { ...item, version: 10_000_000_000 };
  expect(repo.parse({ items: [later] }).items).toEqual([later]);
  for (const invalid of [
    { items: [item, item] },
    { items: [item, { ...item, name: "ALPHA" }] },
    { items: [base] },
    { ...env, items: [item] },
    {},
  ])
    expect(repo.safeParse(invalid).success).toBe(false);
  for (const patch of [
    { version: 0 },
    { version: Number.MAX_SAFE_INTEGER + 1 },
    { version: true },
    { size: 0 },
    { size: 49153 },
    { updated_at: "2026-02-30T00:00:00Z" },
    { updated_by: "" },
    { name: "target" },
    { value },
  ])
    expect(repo.safeParse({ items: [{ ...item, ...patch }] }).success).toBe(false);
  const scope = variableList("production");
  expect(scope.parse({ ...env, items: [base] })).toEqual({ ...env, items: [item] });
  for (const invalid of [
    { ...env, items: [item] },
    { ...env, items: [], environment: "Other" },
    { ...env, items: [], version: 0 },
    { items: [] },
    { ...env, items: Array.from("ABCDEF", (name) => ({ ...base, name, size: 49152 })) },
  ])
    expect(scope.safeParse(invalid).success).toBe(false);
});

test("only the selected revision and byte count can reveal a value", () => {
  for (const environment of [null, "Production"]) {
    const detail = variableDetail(environment, item);
    const valid = { ...item, value, ...(environment ? env : {}) };
    expect(detail.parse(valid).value).toBe(value);
    for (const patch of [
      { environment: "other" },
      { updated_by: "alice" },
      { name: "OTHER" },
      { version: 9 },
      { size: 7 },
      { value: "12345" },
      { value: "12345\0" },
      { extra: true },
    ])
      expect(detail.safeParse({ ...valid, ...patch }).success).toBe(false);
  }
});

test("writes allow revision jumps only in the original scope, and never accept values in receipts", () => {
  for (const environment of [null, "Production"]) {
    const change = { name: item.name, version: 8, environment, value, size: 6 };
    const saved = { name: item.name, ...(environment ? { environment } : {}), version: 19 };
    const deleted = {
      name: item.name,
      deleted: true as const,
      ...(environment ? { environment, version: 19 } : {}),
    };
    const set = receipt(change),
      remove = receipt({ ...change, value: null });
    expect(set.parse(saved)).toEqual(saved);
    expect(remove.parse(deleted)).toEqual(deleted);
    for (const patch of [
      { name: "OTHER" },
      { environment: "other" },
      { version: 8 },
      { version: 0 },
      { value },
    ]) {
      expect(set.safeParse({ ...saved, ...patch }).success).toBe(false);
      expect(remove.safeParse({ ...deleted, ...patch }).success).toBe(false);
    }
    expect(remove.safeParse(saved).success).toBe(false);
    expect(set.safeParse(deleted).success).toBe(false);
  }
});

test("environment capacity excludes the replaced value and stale settings block edits", () => {
  const items = Array.from("ABCDE", (name) => ({ ...item, name, size: 49152 }));
  const list = { ...env, items: [...items, item] };
  expect(problem(draft, list, "x".repeat(16373))).toBeNull();
  expect(problem(draft, list, "x".repeat(16374))).toContain("256 KiB");
  expect(problem(draft, { ...list, version: 10 }, value)).toContain("out of date");
  expect(problem({ ...draft, original: null, name: "target" }, list, value)).toContain(
    "already exists",
  );
});
