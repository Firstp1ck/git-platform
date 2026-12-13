import { expect, test } from "bun:test";
import sample from "../../../docs/fixtures/mirrors.json";
import { responseFailure } from "../../src/api";
import { mirrorURL, mirrors, validSelection, reconnect } from "../../src/mirrors";

test("the mirror listing accepts the frozen review and rejects broken confirmations or untrusted refs", () => {
  const list = mirrors.parse(sample.list);
  expect<unknown>(list).toEqual(sample.list);
  const row = list.items[0]!;
  for (const invalid of [
    { digest: null },
    { digest: "A".repeat(64) },
    { state: "paused" },
    { version: 0 },
    { version: Number.MAX_SAFE_INTEGER + 1 },
    { checked_at: "tomorrow" },
    { interval: 3620 },
    { direction: "pull", on_push: true },
    { total: 1 },
    { changes: [{ ...row.changes[0], ref: "refs/heads/main\x1b[0m" }] },
    { changes: [{ ...row.changes[0], after: "1".repeat(64) }] },
    { changes: Array(26).fill(row.changes[0]), total: 26 },
  ])
    expect(mirrors.safeParse({ ...list, items: [{ ...row, ...invalid }] }).success).toBe(false);
});

test("only canonical repository URLs can collect credentials, including on reconnect", () => {
  const data = mirrors.parse(sample.list);
  const link = { ...data.items[0]!, remote: "" };
  expect(mirrorURL("https://git/a", false)).toBe(true);
  expect(mirrorURL(sample.custom.url, true)).toBe(true);
  for (const url of [
    "http://git.example.org/a",
    "https://git/a",
    "https://git.example.org/a/",
    "https://git.example.org/../a",
    "https://git.example.org/a//b",
    "https://git.example.org:443/a",
    "https://me@git.example.org/a",
    "https://127.0.0.1/a",
    "https://git.example.org/a?x",
    "https://git.example.org/a#x",
    "https://Git.example.org/a",
    "https://git.example.org/%2Fa",
    ...["", "/base"].flatMap((prefix) =>
      ["", ".git", "/child"].map(
        (suffix) => "https://git.example.org" + prefix + "/git/spaces/7/" + "a".repeat(32) + suffix,
      ),
    ),
  ]) {
    expect(mirrorURL(url, true)).toBe(false);
    expect(reconnect(data, { ...link, url })).toBeUndefined();
    expect(mirrors.safeParse({ ...data, items: [{ ...link, url }] }).success).toBe(false);
  }
  const item = data.items[0]!;
  for (const changed of [
    { direction: "pull" as const },
    { remote: "other" },
    { url: item.url + ".git" },
  ])
    expect(reconnect(data, { ...item, ...changed })).toBeUndefined();
  expect(reconnect(data, item)).toEqual(data.remotes[0]!);
});

test("branch filters are exact, unique and bounded by UTF-8 bytes", () => {
  expect(validSelection(["main", "release/v2", "ü".repeat(127) + "x"])).toBe(true);
  for (const invalid of [
    ["main", "main"],
    ["foo bar"],
    [""],
    ["*"],
    ["../a"],
    ["a.lock"],
    ["a//b"],
    ["main:refs"],
    ["ü".repeat(128)],
    Array.from({ length: 33 }, (_, i) => "b" + i),
  ])
    expect(validSelection(invalid)).toBe(false);
});

test("only mirror failures discard untrusted error codes and details", () => {
  const response = new Response(null, { status: 409 });
  const path = "/repos/7/mirrors/1/reconnect";
  const failure = responseFailure(
    path,
    response,
    { code: "example-secret", detail: "example-secret" },
    true,
  );
  expect(failure.message).not.toContain("example-secret");
  expect(failure.code).toBe("http_error");
  expect(responseFailure(path, response, sample.conflict, true).message).toContain("changed");
  expect(
    responseFailure("/repos/7/integrations/hooks", response, sample.conflict, true).message,
  ).toBe(sample.conflict.detail);
});
