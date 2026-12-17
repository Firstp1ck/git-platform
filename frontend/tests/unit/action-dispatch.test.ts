import { expect, test } from "bun:test";
import sample from "../../../wiki/fixtures/actions.json";
import {
  buildInputs,
  dispatchBody,
  dispatchedFor,
  dispatchPath,
  dispatchTarget,
  explainDispatch,
  normalized,
  parseNumber,
  REQUEST_LIMIT,
  requestBytes,
  staleTarget,
  undispatchable,
  type InputRow,
} from "../../src/action-dispatch";
import { policySummary } from "../../src/action-policy";
import { Failure } from "../../src/api";
import { returnTarget, signIn } from "../../src/routes";

const clone = <T>(value: T): T => structuredClone(value);
const { pins: _, ...summary13 } = sample.approved;
const row13 = policySummary.parse(summary13);
const uuid = sample.dispatch_request.request_id;
// The shared receipt dispatches policy #20 v1 at .github/workflows/dispatch.yml.
const target20 = {
  id: 20,
  path: ".github/workflows/dispatch.yml",
  version: 1,
  source_commit: sample.dispatch_request.ref,
};
const sent = {
  target: target20,
  ref: sample.dispatch_request.ref,
  inputs: sample.dispatch_request.inputs as Record<string, string | number | boolean>,
};
let next = 1;
const text = (name: string, value: string): InputRow => ({
  key: next++,
  name,
  type: "text",
  text: value,
  flag: false,
});
const num = (name: string, value: string): InputRow => ({ ...text(name, value), type: "number" });
const bool = (name: string, flag: boolean): InputRow => ({
  ...text(name, ""),
  type: "boolean",
  flag,
});

test("only an enabled latest row that allows workflow_dispatch is a target", () => {
  expect(undispatchable(row13)).toBeNull();
  expect(dispatchTarget(row13)).toEqual({
    id: 13,
    path: ".github/workflows/ci.yml",
    version: 3,
    source_commit: "5".repeat(40),
  });
  expect(undispatchable({ ...row13, triggers: ["push"] })).toBe("trigger");
  expect(undispatchable({ ...row13, enabled: false })).toBe("disabled");
  expect(() => dispatchTarget({ ...row13, triggers: ["push"] })).toThrow();
  expect(() => dispatchTarget({ ...row13, enabled: false })).toThrow();
  expect(dispatchPath("/repos/7", dispatchTarget(row13))).toBe("/repos/7/actions/13/dispatch");
});

test("typed rows become the exact shared request body", () => {
  const built = buildInputs([
    text("greeting", ""),
    bool("verbose", false),
    num("ratio", "0.5"),
    text("level", "high"),
  ]);
  if ("problem" in built) throw new Error(built.problem.message);
  const body = dispatchBody(sample.dispatch_request.ref, built.inputs, uuid);
  expect(JSON.stringify(body)).toBe(JSON.stringify(sample.dispatch_request));
  expect(Object.keys(body)).toEqual(["ref", "inputs", "request_id"]);
  expect(built.names).toEqual([
    { name: "greeting", type: "text" },
    { name: "verbose", type: "boolean" },
    { name: "ratio", type: "number" },
    { name: "level", type: "text" },
  ]);
});

test("values keep their types, Unicode and legal object keys as data", () => {
  const built = buildInputs([
    num("zero", "0"),
    num("negative", " -1.25 "),
    num("exp", "2.5e-3"),
    num("max", "9007199254740991"),
    bool("yes", true),
    text("ünï", "🌿 Ａ\n\t"),
    text("__proto__", "kept"),
    text("constructor", ""),
    text(" ", "space name"),
  ]);
  if ("problem" in built) throw new Error(built.problem.message);
  const json = JSON.parse(JSON.stringify(built.inputs));
  expect(json).toEqual({
    zero: 0,
    negative: -1.25,
    exp: 0.0025,
    max: 9007199254740991,
    yes: true,
    ünï: "🌿 Ａ\n\t",
    ["__proto__"]: "kept",
    constructor: "",
    " ": "space name",
  });
  expect(Object.hasOwn(built.inputs, "__proto__")).toBe(true);
  expect(Object.getPrototypeOf(built.inputs)).toBe(Object.prototype);
  expect(JSON.stringify(built.inputs)).toContain('"__proto__":"kept"');
  expect(buildInputs([])).toEqual({ inputs: {}, names: [] });
});

test("names and values the server cannot store are refused before review", () => {
  const problem = (rows: InputRow[]) => {
    const built = buildInputs(rows);
    return "problem" in built ? built.problem : null;
  };
  expect(problem([text("", "x")])).toMatchObject({
    field: "name",
    message: "Input 1 needs a name.",
  });
  const repeated = text("a", "2");
  expect(problem([text("a", "1"), repeated])).toMatchObject({ key: repeated.key, field: "name" });
  expect(problem([text("a", "1"), repeated])?.message).toStartWith("Input 2 repeats");
  expect(problem([text("a\0", "x")])?.field).toBe("name");
  expect(problem([text("\ud800", "x")])?.field).toBe("name");
  expect(problem([text("a", "x\0")])?.field).toBe("value");
  expect(problem([text("a", "x\udc00y")])?.field).toBe("value");
  // A paired surrogate is a single code point and is valid.
  expect(problem([text("a", "🌿")])).toBeNull();
  for (const bad of [
    "",
    "  ",
    "abc",
    "1e400",
    "-1e400",
    "9007199254740992",
    "-9007199254740993",
    "1.5e300",
    "0x10",
    "1.",
    ".5",
    "+1",
    "01",
    "NaN",
    "Infinity",
    "1_000",
  ])
    expect(problem([num("n", bad)])?.message).toContain("finite decimal");
  expect(parseNumber("-0")).toBe(-0);
  expect(parseNumber("1e2")).toBe(100);
  expect(parseNumber("-9007199254740991")).toBe(-9007199254740991);
});

test("the size check counts the whole request, envelope included", () => {
  const ref = "5".repeat(40);
  const empty = requestBytes(ref, {});
  expect(empty).toBe(JSON.stringify(dispatchBody(ref, {}, uuid)).length);
  // {"ref":"…","inputs":{"a":"…"},"request_id":"…"} with the value filling the rest.
  const fill = REQUEST_LIMIT - requestBytes(ref, { a: "" });
  expect(requestBytes(ref, { a: "x".repeat(fill) })).toBe(REQUEST_LIMIT);
  expect(requestBytes(ref, { a: "x".repeat(fill + 1) })).toBe(REQUEST_LIMIT + 1);
  // Multibyte text counts as UTF-8 bytes.
  expect(requestBytes(ref, { a: "é" }) - requestBytes(ref, { a: "" })).toBe(2);
});

test("the shared receipt matches its request, allowing defaults the server added", () => {
  const schema = dispatchedFor(sent, "alex");
  const parsed = schema.parse(clone(sample.dispatched));
  expect(parsed.latest_attempt.inputs).toEqual(sample.dispatched.latest_attempt.inputs);
  expect(parsed.latest_attempt.jobs).toEqual([]);
  // Coerced text the server normalized still matches.
  const coerced = clone(sample.dispatched);
  Object.assign(coerced.latest_attempt.inputs, { verbose: true, ratio: 2 });
  expect(
    dispatchedFor(
      { ...sent, inputs: { ...sent.inputs, verbose: "TRUE", ratio: "2" } },
      "alex",
    ).safeParse(coerced).success,
  ).toBe(true);
  expect(normalized(3, 3)).toBe(true);
  expect(normalized("3.0", 3)).toBe(true);
  expect(normalized(false, "false")).toBe(false);
  expect(normalized(0, false)).toBe(false);
});

test("text sent for a numeric input follows the server's decimal conversions", () => {
  expect(normalized("1_2.5", 12.5)).toBe(true);
  expect(normalized("٠", 0)).toBe(true);
  expect(normalized(" +.２e-１ ", 0.02)).toBe(true);
  expect(normalized("0x10", 16)).toBe(false);
  expect(normalized("0b10", 2)).toBe(false);
  expect(normalized("1__2", 12)).toBe(false);
  expect(normalized("1_.2", 1.2)).toBe(false);
  expect(normalized("1_2.5", 12)).toBe(false);
});

test("a receipt for anything other than this first manual attempt is refused", () => {
  const mutate = (change: (r: typeof sample.dispatched) => void, user = "alex") => {
    const copy = clone(sample.dispatched);
    change(copy);
    return dispatchedFor(sent, user).safeParse(copy).success;
  };
  expect(mutate(() => {})).toBe(true);
  expect(mutate(() => {}, "sam")).toBe(false);
  expect(mutate((r) => (r.source_commit = "6".repeat(40)))).toBe(false);
  expect(mutate((r) => (r.path = ".github/workflows/ci.yml"))).toBe(false);
  expect(mutate((r) => (r.event_name = "push"))).toBe(false);
  expect(mutate((r) => (r.latest_attempt.policy_id = 21))).toBe(false);
  expect(mutate((r) => (r.latest_attempt.policy_version = 2))).toBe(false);
  expect(mutate((r) => (r.latest_attempt.trigger_kind = "automatic"))).toBe(false);
  expect(mutate((r) => (r.latest_attempt.triggering_actor = "sam"))).toBe(false);
  expect(mutate((r) => (r.latest_attempt.actor = "sam"))).toBe(false);
  expect(
    mutate((r) => {
      r.latest_attempt.attempt_number = 2;
      r.attempts[0]!.attempt_number = 2;
    }),
  ).toBe(false);
  expect(mutate((r) => (r.attempt_count = 2))).toBe(false);
  expect(mutate((r) => (r.status = "running"))).toBe(false);
  expect(mutate((r) => (r.attempts[0]!.admission_id = 10))).toBe(false);
  expect(mutate((r) => (r.attempts = []))).toBe(false);
  expect(mutate((r) => r.attempts.push(clone(r.attempts[0]!)))).toBe(false);
  expect(mutate((r) => Object.assign(r, { extra: 1 }))).toBe(false);
  expect(mutate((r) => Object.assign(r.latest_attempt, { extra: 1 }))).toBe(false);
  expect(mutate((r) => (r.latest_attempt.inputs.verbose = true as never))).toBe(false);
  expect(mutate((r) => (r.latest_attempt.inputs.ratio = 0.25))).toBe(false);
  expect(mutate((r) => (r.latest_attempt.inputs.greeting = "hi"))).toBe(false);
  expect(mutate((r) => delete (r.latest_attempt.inputs as Record<string, unknown>).level)).toBe(
    false,
  );
  expect(mutate((r) => (r.latest_attempt.inputs = [] as never))).toBe(false);
  expect(mutate((r) => Object.assign(r.latest_attempt.inputs, { nested: {} }))).toBe(false);
  // The server saves this receipt before advancing the graph and creating any jobs.
  for (const status of ["waiting", "nonsense"]) {
    expect(
      mutate((r) => {
        (r.latest_attempt.jobs as unknown[]).push({
          id: 4,
          job_id: "build",
          status,
          reused_from: null,
        });
      }),
    ).toBe(false);
  }
});

test("a received __proto__ input is compared as data", () => {
  const copy = clone(sample.dispatched);
  const raw = JSON.parse(
    JSON.stringify(copy).replace('"greeting":""', '"greeting":"","__proto__":"x"'),
  );
  const withKey = { ...sent, inputs: Object.fromEntries([["__proto__", "x"]]) };
  expect(dispatchedFor(withKey, "alex").safeParse(raw).success).toBe(true);
  expect(dispatchedFor(withKey, "alex").safeParse(copy).success).toBe(false);
});

test("guidance never repeats server text for inputs and keeps lost replies uncertain", () => {
  const target = dispatchTarget(row13);
  const fail = (code: string, status = 409, detail = "detail") =>
    explainDispatch(new Failure(code, detail, false, status, true), target);
  expect(
    explainDispatch(new Failure("server_error", "raw-value", true, 502), target),
  ).not.toContain("raw-value");
  expect(fail("actions_invalid", 400, "raw-value")).not.toContain("raw-value");
  expect(fail("actions_input_type", 400, "Input 'verbose' got 'hunter2'")).not.toContain("hunter2");
  expect(fail("actions_input_unknown", 400, "secret-value")).toContain("does not declare");
  expect(fail("actions_input_choice", 400, "secret-value")).not.toContain("secret-value");
  expect(fail("actions_policy_changed")).toContain("newer version replaced policy #13");
  expect(fail("actions_policy_disabled")).toContain("disabled");
  expect(fail("actions_execution_disabled")).toContain("operator");
  expect(fail("actions_pool_unavailable")).toContain("runner pool");
  expect(fail("actions_trigger_not_approved")).toContain("does not allow manual runs");
  expect(fail("actions_approval_mismatch")).toContain("differ from the approved revision");
  expect(fail("actions_queue_full")).toContain("waiting runs");
  expect(fail("request_id_conflict")).toContain("Review the run again");
  expect(fail("not_found", 404)).toContain("cannot start YAML workflows");
  expect(fail("forbidden", 403)).toContain("write access");
  expect(fail("weird code with 'value'", 418, "value")).toBe(
    "The server refused the run with HTTP 418. Nothing was started.",
  );
  expect(explainDispatch(new Failure("bad_response", "x", true), target)).toContain(
    "may or may not have started",
  );
  expect(
    explainDispatch(new Failure("network", "Could not reach the server.", true), target),
  ).toContain("Could not reach the server. The run may or may not have started.");
  expect(
    explainDispatch(new Failure("recovery_required", "", false, 503, true), target, true),
  ).toContain("could not confirm the original run");
  expect(explainDispatch(new Failure("csrf_failed", "", false, 403, true), target, true)).toContain(
    "recover the original result",
  );
  expect(staleTarget(new Failure("actions_policy_changed", ""))).toBe(true);
  expect(staleTarget(new Failure("actions_input_type", ""))).toBe(false);
});

test("sign-in returns to a dispatch page but to nothing malformed", () => {
  for (const path of ["/repos/7/actions/12/dispatch", "/repos/7/actions/12"])
    expect(returnTarget("?next=" + encodeURIComponent(path))).toBe(path);
  for (const path of [
    "/repos/7/actions/0/dispatch",
    "/repos/7/actions/dispatch",
    "/repos/7/actions/12/dispatch/x",
    "/repos/7/runs/12/dispatch",
    "/repos/7/projects/12/dispatch",
  ])
    expect(returnTarget("?next=" + encodeURIComponent(path))).toBe("/");
  expect(signIn({ pathname: "/repos/7/actions/12/dispatch", search: "" })).toBe(
    "/login?next=" + encodeURIComponent("/repos/7/actions/12/dispatch"),
  );
});
