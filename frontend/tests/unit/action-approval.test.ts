import { expect, test } from "bun:test";
import sample from "../../../wiki/fixtures/actions.json";
import {
  approvalBody,
  approvalTarget,
  explainApproval,
  fingerprintChanged,
  ineligible,
  keepsAttempt,
  receiptFor,
} from "../../src/action-approval";
import { previewReport } from "../../src/action-preview";
import { Failure } from "../../src/api";

const clone = <T>(value: T): T => structuredClone(value);
const changed = previewReport.parse(sample.preview);
const initial = previewReport.parse(sample.preview_initial);
const uuid = "0f0e0d0c-0b0a-4908-8706-050403020100";

test("a changed preview approves its resolved commit at the current decimal version", () => {
  const target = approvalTarget(changed, "main");
  expect(target).toMatchObject({
    path: sample.preview.path,
    ref: sample.preview.source_commit,
    version: "2",
    currentId: 12,
    requested: "main",
  });
  const body = approvalBody(target, uuid);
  expect(body).toEqual({
    path: ".github/workflows/ci.yml",
    ref: "5".repeat(40),
    version: "2",
    request_id: uuid,
  });
  expect(Object.keys(body)).toEqual(["path", "ref", "version", "request_id"]);
});

test("a first approval sends version zero and accepts any new policy ID", () => {
  const target = approvalTarget(initial, "5".repeat(40));
  expect(approvalBody(target, uuid).version).toBe("0");
  expect(target.currentId).toBeNull();
  const receipt = { ...clone(sample.approved), id: 1, version: 1 };
  expect(receiptFor(target, "lab").safeParse(receipt).success).toBe(true);
});

test("a disabled current policy stays eligible and keeps its version", () => {
  const disabled = clone(sample.preview);
  disabled.current_policy = {
    ...disabled.current_policy,
    id: 14,
    version: 4,
    enabled: false,
    matches_active_approval: false,
    approval_fingerprint: sample.preview.approval_fingerprint,
  };
  const report = previewReport.parse(disabled);
  expect(ineligible(report)).toBeNull();
  const target = approvalTarget(report, "main");
  expect(target.version).toBe("4");
  const receipt = { ...clone(sample.approved), id: 15, version: 5 };
  expect(receiptFor(target, "lab").safeParse(receipt).success).toBe(true);
});

test("matching, invalid and unsupported previews offer no approval", () => {
  const matched = clone(sample.preview);
  matched.current_policy = {
    ...matched.current_policy,
    approval_fingerprint: sample.preview.approval_fingerprint,
    matches_active_approval: true,
  };
  expect(ineligible(previewReport.parse(matched))).toBe("matched");
  expect(ineligible(previewReport.parse(sample.preview_invalid))).toBe("status");
  expect(ineligible(previewReport.parse(sample.preview_unsupported))).toBe("status");
  expect(() => approvalTarget(previewReport.parse(matched), "main")).toThrow();
});

test("the shared approval receipt passes and every identity mismatch fails", () => {
  const target = approvalTarget(changed, "main");
  const schema = receiptFor(target, "lab");
  expect(schema.safeParse(sample.approved).success).toBe(true);
  const bad: [string, unknown][] = [
    ["disabled", sample.disabled],
    ["path", { ...sample.approved, path: ".github/workflows/other.yml" }],
    ["commit", { ...sample.approved, source_commit: "6".repeat(40) }],
    ["actor", { ...sample.approved, author: "someone" }],
    ["same version", { ...sample.approved, version: 2 }],
    ["skipped version", { ...sample.approved, version: 4 }],
    ["old id", { ...sample.approved, id: 12 }],
    ["executable", { ...sample.approved, executable: true }],
    ["no pins", (({ pins: _, ...rest }) => rest)(clone(sample.approved))],
    ["bad pin", { ...sample.approved, pins: [{ ...sample.approved.pins[0], kind: "other" }] }],
    ["string version", { ...sample.approved, version: "3" }],
    ["not an object", null],
  ];
  for (const [name, value] of bad)
    expect({ name, ok: schema.safeParse(value).success }).toEqual({ name, ok: false });
  expect(receiptFor(target, "other").safeParse(sample.approved).success).toBe(false);
});

test("a recorded fingerprint different from the preview is reported, not refused", () => {
  const target = approvalTarget(changed, "main");
  const moved = { ...clone(sample.approved), approval_fingerprint: "e".repeat(64) };
  const receipt = receiptFor(target, "lab").parse(moved);
  expect(fingerprintChanged(target, receipt)).toBe(true);
  expect(fingerprintChanged(target, receiptFor(target, "lab").parse(sample.approved))).toBe(false);
});

test("unknown outcomes keep the request ID through CSRF, throttling and repository recovery", () => {
  const network = new Failure("network", "Could not reach the server.", true);
  const malformed = new Failure("bad_response", "Unexpected.", true);
  const stale = new Failure("actions_policy_changed", "Refresh.", false, 409, true);
  const csrf = new Failure("csrf_failed", "CSRF.", false, 403, true);
  const throttled = new Failure("throttled", "Too many attempts.", false, 429, true);
  const recovery = new Failure("recovery_required", "Recovery needed.", false, 503, true);
  expect(keepsAttempt(recovery, false)).toBe(false);
  expect(keepsAttempt(recovery, true)).toBe(true);
  expect(keepsAttempt(network, false)).toBe(true);
  expect(keepsAttempt(malformed, false)).toBe(true);
  expect(keepsAttempt(stale, true)).toBe(false);
  expect(keepsAttempt(csrf, false)).toBe(false);
  expect(keepsAttempt(csrf, true)).toBe(true);
  expect(keepsAttempt(throttled, false)).toBe(false);
  expect(keepsAttempt(throttled, true)).toBe(true);
  expect(explainApproval(malformed)).toContain("may or may not have been recorded");
  expect(explainApproval(stale)).toContain("Validate again");
});

test("refusals from the shared examples explain the next step", () => {
  const cases: [string, number, string][] = [
    ["actions_policy_changed", 409, "changed after the preview"],
    ["request_id_conflict", 409, "already used this request ID"],
    ["actions_unsupported", 400, "found it unsupported: job key is outside"],
    ["not_found", 404, "cannot approve Actions workflows"],
    ["forbidden", 403, "Only the repository owner"],
    ["invalid_input", 400, "refused the approval fields"],
  ];
  const details: Record<string, string> = {
    actions_unsupported: sample.approve_unsupported.detail,
  };
  for (const [code, status, text] of cases) {
    const error = new Failure(code, details[code] ?? "detail", false, status, true);
    expect(explainApproval(error)).toContain(text);
  }
});
