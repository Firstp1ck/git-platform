import { expect, test } from "bun:test";
import sample from "../../../wiki/fixtures/runs.json";
import { dispatchTokens, issuedDispatch, responseFailure } from "../../src/api";
import {
  history,
  log,
  logLines,
  requirements,
  run,
  runnerChecks,
  runs,
  validated,
  visible,
  workflow,
  workflows,
} from "../../src/automation";
import { returnTarget } from "../../src/routes";

test("automation responses retain pins, nulls and disabled dependencies", () => {
  for (const item of [sample.workflow, sample.reusable, sample.caller, sample.blocked_caller])
    expect<unknown>(workflow.parse(item)).toEqual(item);
  expect<unknown>(workflows.parse(sample.workflows)).toEqual(sample.workflows);
  expect<unknown>(history.parse(sample.history)).toEqual(sample.history);
  expect<unknown>(validated.parse(sample.validated)).toEqual(sample.validated);
  expect<unknown>(runs.parse(sample.runs)).toEqual(sample.runs);
  for (const item of [sample.waiting, sample.run]) expect<unknown>(run.parse(item)).toEqual(item);
  expect(run.safeParse({ ...sample.run, oid: "0".repeat(41) }).success).toBe(false);
  expect<unknown>(runnerChecks.parse(sample.runner_checks)).toEqual(sample.runner_checks);
  for (const item of [sample.requirements, sample.unprotected])
    expect<unknown>(requirements.parse(item)).toEqual(item);
  for (const item of [sample.log, sample.expired, sample.unpublished_log])
    expect<unknown>(log.parse(item)).toEqual(item);
});
test("dispatch credential failures never reflect details, including child operations and static HTTP errors", () => {
  expect<unknown>(dispatchTokens.parse(sample.dispatch_tokens)).toEqual(sample.dispatch_tokens);
  expect<unknown>(issuedDispatch.parse(sample.created_dispatch_token)).toEqual(
    sample.created_dispatch_token,
  );
  expect(
    issuedDispatch.safeParse({ ...sample.created_dispatch_token, token: "run_short" }).success,
  ).toBe(false);
  for (const path of ["", "?before=2", "/3/revoke"])
    for (const status of [400, 403, 404, 409, 413, 429, 500]) {
      const problem = responseFailure(
        "/account/dispatch-tokens" + path,
        new Response(null, { status }),
        { code: "unknown", detail: "private value" },
        true,
      );
      expect(problem.message).not.toContain("private value");
    }
});
test("step-relative search is literal and case-sensitive, merges context and preserves blank lines", () => {
  const lines = [
    { step: "a", text: "\nA.\nA.\nA1\na.\n" },
    { step: "b", text: "A." },
  ];
  expect(logLines(lines, "a", "A.", 1).map((r) => [r.line, r.match, r.text])).toEqual([
    [1, false, ""],
    [2, true, "A."],
    [3, true, "A."],
    [4, false, "A1"],
  ]);
  expect(logLines(lines, "", "A.", 0).map((r) => [r.step, r.line])).toEqual([
    ["a", 2],
    ["a", 3],
    ["b", 1],
  ]);
  expect(logLines([{ step: "a", text: "\n\n" }], "", "", 0)).toHaveLength(2);
  expect(visible("\u001b[2J\t\r\u202e\u009b")).toBe("\\u001b[2J\\u0009\\u000d\\u202e\\u009b");
});
test("only safe run links return from sign-in", () => {
  for (const path of ["/repos/7/runs", "/repos/7/runs?ref=fix%2Fhttp", "/repos/7/runs/51"])
    expect(returnTarget("?next=" + encodeURIComponent(path))).toBe(path);
  for (const id of ["0", "-1", "new", "001", "1/2", "1234567890123456789"])
    expect(returnTarget("?next=/repos/7/runs/" + id)).toBe("/");
});
