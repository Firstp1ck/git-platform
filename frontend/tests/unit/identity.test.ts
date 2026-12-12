import { expect, test } from "bun:test";
import identity from "../../../docs/fixtures/identity.json";
import { repo, tokens, issued, grants, audit, explore } from "../../src/api";
import { returnTarget, signIn } from "../../src/routes";

test("return paths accept only recognized local routes and keep encoded query data", () => {
  for (const pathname of [
    "/account",
    "/new",
    "/notifications",
    "/explore",
    "/repos/7",
    "/repos/7/search",
    "/repos/7/issues/new",
    "/repos/7/pulls/42",
    "/repos/7/settings",
  ]) {
    const search = "?path=dir%2Fa%23b&tab=discussion";
    expect(returnTarget(signIn({ pathname, search }).slice(6))).toBe(pathname + search);
  }
  for (const invalid of [
    "http://invalid.test",
    "//invalid.test",
    "/\\bad",
    "/repos/1/../account",
    "/login",
    "/recover",
    "/repos/0",
    "/repos/5/unknown",
    "/repos/05",
    "/repos/5/issues/00",
    "/new\n",
    "/account?x=\u007f",
    "/explore?\\",
    "/notifications#fragment",
  ]) {
    expect(returnTarget("?next=" + encodeURIComponent(invalid))).toBe("/");
  }
  expect(returnTarget("?next=/account&next=/explore")).toBe("/");
});

test("the Stage 2 response schemas require positive capability information and scoped metadata", () => {
  expect(repo.safeParse({ ...identity.private, can_collaborate: undefined }).success).toBe(false);
  expect(repo.parse(identity.read_token).can_collaborate).toBe(false);
  expect(repo.parse(identity.downgraded_write_token).can_collaborate).toBe(true);
  expect(explore.safeParse(identity.member_explore).success).toBe(true);
  expect(grants.safeParse(identity.access).success).toBe(true);
  expect(audit.safeParse(identity.audit).success).toBe(true);
  expect(tokens.safeParse(identity.tokens).success).toBe(true);
  expect(issued.safeParse(identity.created_token).success).toBe(true);
  expect(
    tokens.safeParse({ items: [{ ...identity.tokens.items[0], issuance_id: null }], next: null })
      .success,
  ).toBe(false);
});

test("sign-in accepts case and trailing slash variants of local routes", () => {
  expect(returnTarget("?next=%2Fnotifications%2F%3Fstate%3Ddone")).toBe(
    "/notifications?state=done",
  );
  expect(returnTarget("?next=%2FREPOS%2F7%2FPulls%2F42%2F%3Fref%3DFix")).toBe(
    "/repos/7/pulls/42?ref=Fix",
  );
  expect(returnTarget("?next=%2F%2F%3Fref%3DFix")).toBe("/");
});

test("token metadata accepts the canonical UUID variants emitted by the server", () => {
  const item = { ...identity.tokens.items[0], issuance_id: "12345678-90ab-4def-c123-456789abcdef" };
  expect(tokens.safeParse({ items: [item], next: null }).success).toBe(true);
  expect(tokens.safeParse({ items: [{ ...item, issuance_id: "bad" }], next: null }).success).toBe(
    false,
  );
});
