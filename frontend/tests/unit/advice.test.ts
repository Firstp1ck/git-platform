import { expect, test } from "bun:test";
import sample from "../../../wiki/fixtures/advice.json";
import { advice, advicePolicy, previewCommand, shellOrigin } from "../../src/advice";

test("members can read shared advice after the operator withdraws a saved route", () => {
  expect<unknown>(advicePolicy.parse(sample.policy)).toEqual(sample.policy);
  expect(advicePolicy.safeParse({ ...sample.policy, available: [] }).success).toBe(true);
  expect<unknown>(advice.parse(sample.advice)).toEqual(sample.advice);
  for (const enabled of [["unknown"], ["openai-api", "openai-api"]])
    expect(advicePolicy.safeParse({ ...sample.policy, enabled }).success).toBe(false);
  const items = [...sample.advice.items, { ...sample.advice.items[0], id: 42, body: "\ufeff\n" }];
  expect<unknown>(advice.parse({ items, next: null }).items).toEqual(items);
  for (const body of ["  ", "\u0085", "\u001c", "🐈".repeat(16001)])
    expect(
      advice.safeParse({ items: [{ ...sample.advice.items[0], body }], next: null }).success,
    ).toBe(false);
});

test("Linux preview pins the actual web origin without inheriting the other host variable", () => {
  expect(shellOrigin("http://127.0.0.1")).toBe(
    "env -u GIT_PLATFORM_HTTPS_ORIGIN GIT_PLATFORM_URL='http://127.0.0.1:80'",
  );
  for (const origin of ["https://git.example.org", "https://git.example.org:8443"]) {
    expect(shellOrigin(origin)).toBe(
      "env -u GIT_PLATFORM_URL GIT_PLATFORM_HTTPS_ORIGIN='" + origin + "'",
    );
  }
  for (const origin of [
    "http://localhost:8000",
    "http://127.0.0.1:0",
    "http://127.0.0.1:65536",
    "http://git.example.org",
    "https://127.0.0.1",
    "https://0x7f.1",
    "https://[::1]",
    "https://.example",
    "https://invalid-.host",
    "https://bad.host:65536",
    "https://git.example.org/path",
    "https://git.example.org'; echo hello",
    "https://example.org\n",
    "https://lab@git.example.org",
  ]) {
    expect(previewCommand(origin, sample.preview)).toBeUndefined();
  }
});

test("only validated quoted arguments enter the preview, never server instructions or answer text", () => {
  expect(previewCommand(sample.origin, { ...sample.preview, command: "echo change" })).toEqual(
    "env -u GIT_PLATFORM_HTTPS_ORIGIN GIT_PLATFORM_URL='http://127.0.0.1:8000' python3.13 cli/gp.py advice preview '7' '42' --route 'openai-api' --model 'example-model' --version '1' --generation '2' --base-oid '3333333333333333333333333333333333333333' --head-oid '7777777777777777777777777777777777777777'",
  );
  for (const [key, invalid] of Object.entries({
    repo_id: [0, -1, "7", Number.MAX_SAFE_INTEGER + 1],
    number: [0, 1.1, "1; echo"],
    generation: [0, NaN],
    version: [-1, "0"],
    route: ["openai-api'", "new-provider", "__proto__"],
    model: ["", "-flag", "a\n", "b a", "x'&", "a".repeat(101), "$(example)"],
    head_oid: ["b".repeat(41), "x".repeat(40)],
    base_oid: ["", "1".repeat(39) + "'"],
  })) {
    for (const value of invalid)
      expect(previewCommand(sample.origin, { ...sample.preview, [key]: value })).toBeUndefined();
  }
  expect(
    previewCommand(sample.origin, {
      ...sample.preview,
      version: 0,
      model: "Z_9." + "a".repeat(96),
    }),
  ).toContain("--version '0'");
});
