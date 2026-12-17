import { expect, test } from "bun:test";
import sample from "../../../wiki/fixtures/actions.json";
import {
  disableBody,
  disablePath,
  disableTarget,
  disabledReceiptFor,
  explainDisable,
  staleTarget,
} from "../../src/action-disable";
import { policySummary } from "../../src/action-policy";
import { Failure } from "../../src/api";

const clone = <T>(value: T): T => structuredClone(value);
const { pins: _, ...summary13 } = sample.approved;
const row = policySummary.parse(summary13);
const target = disableTarget(row);
const uuid = "0f0e0d0c-0b0a-4908-8706-050403020100";

test("the request names the captured policy in the path and sends only the request ID", () => {
  expect(disablePath("/repos/7", target)).toBe("/repos/7/actions/13/disable");
  const body = disableBody(uuid);
  expect(body).toEqual({ request_id: uuid });
  expect(Object.keys(body)).toEqual(["request_id"]);
  expect(target).toEqual({
    id: 13,
    path: ".github/workflows/ci.yml",
    version: 3,
    source_commit: "5".repeat(40),
    approval_fingerprint: sample.approved.approval_fingerprint,
    root_sha256: sample.approved.root_sha256,
    graph_sha256: sample.approved.graph_sha256,
  });
});

test("a disabled row is never a target", () => {
  const { pins: _pins, ...disabled } = sample.disabled;
  expect(() => disableTarget(policySummary.parse(disabled))).toThrow();
});

test("the shared disabled revision is the receipt for policy 13 by its author", () => {
  expect(disabledReceiptFor(target, "lab").safeParse(sample.disabled).success).toBe(true);
  // A later ID with the same next version is still a receipt for this request.
  expect(
    disabledReceiptFor(target, "lab").safeParse({ ...clone(sample.disabled), id: 40 }).success,
  ).toBe(true);
});

test("mismatched receipts are refused", () => {
  const bad: ((p: any) => void)[] = [
    (p) => (p.enabled = true),
    (p) => (p.id = 13),
    (p) => (p.id = 12),
    (p) => (p.version = 5),
    (p) => (p.version = 3),
    (p) => (p.path = ".github/workflows/other.yml"),
    (p) => (p.source_commit = "6".repeat(40)),
    (p) => (p.approval_fingerprint = "e".repeat(64)),
    (p) => (p.root_sha256 = "e".repeat(64)),
    (p) => (p.graph_sha256 = "e".repeat(64)),
    (p) => (p.author = "someone"),
    (p) => (p.executable = true),
    (p) => delete p.pins,
    (p) => (p.pins[0].kind = "unknown"),
  ];
  for (const change of bad) {
    const value = clone(sample.disabled);
    change(value);
    expect(disabledReceiptFor(target, "lab").safeParse(value).success).toBe(false);
  }
  expect(disabledReceiptFor(target, "other").safeParse(sample.disabled).success).toBe(false);
});

test("refusals explain the next step and say whether anything may have been recorded", () => {
  const fail = (code: string, uncertain = false) =>
    explainDisable(new Failure(code, "Rejected " + code, uncertain), target);
  expect(fail("actions_policy_changed")).toContain("newer version replaced policy #13");
  expect(fail("actions_policy_disabled")).toContain("already disabled");
  expect(fail("request_id_conflict")).toContain("already used this request ID");
  expect(fail("not_found")).toContain("Nothing was recorded");
  expect(fail("forbidden")).toContain("Only the repository owner");
  expect(fail("bad_response", true)).toContain("may or may not have been recorded");
  expect(fail("network", true)).toContain("may or may not have been recorded");
  expect(staleTarget(new Failure("actions_policy_changed", ""))).toBe(true);
  expect(staleTarget(new Failure("actions_policy_disabled", ""))).toBe(true);
  expect(staleTarget(new Failure("request_id_conflict", ""))).toBe(false);
});
