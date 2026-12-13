import { expect, test } from "bun:test";
import sample from "../../../wiki/fixtures/spaces.json";
import { responseFailure } from "../../src/api";
import { returnTarget } from "../../src/routes";
import {
  confirmed,
  modeView,
  space,
  spaces,
  spaceFile,
  spacePulls,
  spacePull,
  spaceStatus,
  spaceAudit,
  spaceRemote,
  plan,
  spaceToken,
  changesRequested,
} from "../../src/spaces";

const path = "/repos/7/spaces/" + sample.detail.id;
test("Hybrid contract examples round-trip every field and publisher assignment", () => {
  for (const [schema, data] of [
    [modeView, sample.mode],
    [spaces, sample.spaces],
    [space, sample.detail],
    [plan, sample.preview],
    [confirmed, sample.confirmed],
    [spaceFile, sample.file],
    [spacePulls, sample.pulls],
    [spacePull, sample.pull],
    [spaceStatus, sample.status],
    [spaceAudit, sample.audit],
  ] as const) {
    expect<unknown>(schema.parse(data)).toEqual(data);
  }
  const publishers = [{ user: "ben", base: "main" }];
  expect(space.parse({ ...sample.detail, publishers }).publishers).toEqual(publishers);
  for (const bad of [{ id: "../x" }, { sealed: true }, { publishers: ["ben"] }, { role: "admin" }])
    expect(space.safeParse({ ...sample.detail, ...bad }).success).toBe(false);
  expect(
    spaceToken.safeParse({ ...sample.detail.tokens[0], token: "spc_" + "x".repeat(43) }).success,
  ).toBe(true);
  expect(
    spaceToken.safeParse({ ...sample.detail.tokens[0], token: "pkg_" + "x".repeat(43) }).success,
  ).toBe(false);
});
test("space links and commands bind the current project and origin without private queries", () => {
  const data = space.parse(sample.detail);
  const origin = "http://127.0.0.1:8000";
  expect(spaceRemote(origin, 7, data)).toBe(data.clone_url);
  for (const host of ["http://other", "https://127.0.0.1:8000", origin + ":80"])
    expect(spaceRemote(host, 7, data)).toBeUndefined();
  for (const url of [
    data.clone_url + "?secret",
    data.clone_url + "#x",
    data.clone_url + "/../" + data.id + ".git",
    data.clone_url.replace("/7/", "/8/"),
  ])
    expect(spaceRemote(origin, 7, { ...data, clone_url: url })).toBeUndefined();
  for (const suffix of ["", "/pulls", "/pulls/1", "/pulls/new", "/access", "/code"])
    expect(returnTarget("?next=" + path + suffix + "?name=secret")).toBe(path + suffix);
  for (const suffix of ["/pulls/01", "/pulls/-1", "/code/secret", "/../access", "bad"])
    expect(returnTarget("?next=" + path + suffix)).toBe("/");
});
test("private reads, writes and issuance mask even unknown errors", () => {
  for (const target of [
    "/repositories",
    "/repos/7/mode",
    "/repos/7/space-preview",
    "/repos/7/space-confirm",
    path,
    path + "/tokens",
    path + "/tokens/1/revoke",
    path + "/files/1/content",
    path + "/blob?ref=main",
  ]) {
    for (const code of [
      "invalid_password",
      "forbidden",
      "unexpected",
      "plan_changed",
      "space_changed",
      "invalid_input",
    ]) {
      const problem = responseFailure(
        target,
        new Response(null, { status: 400 }),
        { code, detail: "sensitive value" },
        true,
      );
      expect(problem.message).not.toContain("sensitive");
    }
  }
});
test("only current requests for changes block a merge until the same reviewer approves", () => {
  const pr = spacePull.parse(sample.pull);
  const comment = { ...pr.comments[0]!, action: "request_changes" };
  for (const stale of [{ generation: 0 }, { base_oid: pr.head_oid }, { head_oid: pr.base_oid }]) {
    expect(changesRequested({ ...pr, comments: [{ ...comment, ...stale }] })).toBe(false);
  }
  expect(
    changesRequested({
      ...pr,
      comments: [comment, { ...comment, author: "eve", action: "approve" }],
    }),
  ).toBe(true);
  expect(changesRequested({ ...pr, comments: [comment, ...pr.comments] })).toBe(false);
});
test("a legacy HTML 404 lets the creator make another explicit choice", () => {
  const problem = responseFailure("/repositories", new Response(null, { status: 404 }), null, true);
  expect(problem.uncertain).toBe(false);
  expect(problem.message).toContain("does not support");
});
