import { expect, test } from "bun:test";
import {
  problem,
  readValue,
  receipt,
  secretList,
  secureOrigin,
  type Change,
} from "../../src/action-secrets";
import { returnTarget } from "../../src/routes";

const time = "2026-01-01T00:00:00.000001Z";
const row = { name: "TARGET", version: 5, updated_by: "lab", created_at: time, updated_at: time };
const list = { environment: "Production", version: 19, items: [row] };
const change: Change = {
  operation: "Replace",
  name: row.name,
  environment: list.environment,
  version: list.version,
};

test("only ordered metadata with distinct row and scope versions is readable", () => {
  const parse = secretList("production");
  expect(parse.parse(list)).toEqual(list);
  for (const invalid of [
    { ...list, environment: "other" },
    { ...list, version: 4 },
    { ...list, version: 0 },
    { ...list, items: [row, row] },
    { ...list, items: [row, { ...row, name: "A" }] },
    { ...list, unexpected: true },
    ...[
      { value: crypto.randomUUID() },
      { name: "github_test" },
      { version: 1.5 },
      { version: 0 },
      { updated_by: "<a>" },
      { created_at: "2026-02-30T00:00:00Z" },
    ].map((fields) => ({ ...list, items: [{ ...row, ...fields }] })),
  ])
    expect(parse.safeParse(invalid).success).toBe(false);
  expect(secretList(null).safeParse(list).success).toBe(false);
  expect(secretList(null).parse({ items: [row] }).items).toEqual([row]);
});

test("creation never replaces a row and stale scope revisions cannot be confirmed", () => {
  expect(problem(change, list)).toBeNull();
  expect(problem({ ...change, operation: "Create", name: "target" }, list)).toMatch(
    /already exists/,
  );
  expect(problem({ ...change, version: 5 }, list)).toMatch(/out of date/);
  expect(problem(change, { ...list, items: [] })).toMatch(/out of date/);
  expect(problem({ ...change, operation: "Create", name: "OTHER" }, list)).toBeNull();
  expect(
    problem(
      { ...change, environment: null, version: 5 },
      { environment: null, version: null, items: [{ ...row, version: 6 }] },
    ),
  ).toMatch(/out of date/);
});

test("receipts match the operation and target and permit version jumps", () => {
  const result = { name: row.name, environment: list.environment, version: 81 };
  expect(receipt(change).safeParse(result).success).toBe(true);
  for (const fields of [
    { version: 19 },
    { name: "OTHER" },
    { environment: "production" },
    { deleted: true },
    { value: crypto.randomUUID() },
  ])
    expect(receipt(change).safeParse({ ...result, ...fields }).success).toBe(false);
  const deletion = { ...change, operation: "Delete" as const };
  expect(receipt(deletion).safeParse({ ...result, deleted: true }).success).toBe(true);
  expect(
    receipt({ ...deletion, environment: null }).safeParse({ name: row.name, deleted: true })
      .success,
  ).toBe(true);
});

test("UTF-8 input preserves exact bytes and rejects malformed or oversized files", async () => {
  const value = "\ufeff " + crypto.randomUUID() + "\r\nβ\n";
  const file = (data: BlobPart) => new File([data], "fixture");
  expect((await readValue(file(value))) === value).toBe(true);
  const limit = crypto.randomUUID().slice(0, 16).repeat(3072);
  expect((await readValue(limit)) === limit).toBe(true);
  for (const input of [
    file(new Uint8Array([255])),
    file(limit + " "),
    file(value + "\0"),
    "",
    limit + "β",
    "\ud800",
  ])
    expect((await readValue(input)) === null).toBe(true);
});

test("only secure or loopback origins allow editing and sign-in drops queries", () => {
  for (const hostname of ["127.0.0.1", "localhost", "[::1]"])
    expect(secureOrigin({ protocol: "http:", hostname })).toBe(true);
  expect(secureOrigin({ protocol: "http:", hostname: "localhost.example" })).toBe(false);
  expect(secureOrigin({ protocol: "https:", hostname: "example.test" })).toBe(true);
  expect(returnTarget("?next=/repos/7/actions/secrets?extra")).toBe("/repos/7/actions/secrets");
  expect(returnTarget("?next=/repos/0/actions/secrets")).toBe("/");
});
