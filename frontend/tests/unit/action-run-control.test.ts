import { expect, test } from "bun:test";
import a from "../../../wiki/fixtures/actions.json";
import {
  controlBody,
  controlReceipt,
  parseJobs,
  type Selection,
  type Target,
} from "../../src/action-run-control";
import { run } from "../../src/action-runs";

const observed: Target = {
  id: a.run.id,
  number: a.run.number,
  path: a.run.path,
  source_commit: a.run.source_commit,
  attempt_count: 1,
  attemptId: a.run_cancelling.latest_attempt.id,
  selection: { kind: "cancel" },
};
const cancel = controlReceipt(observed, "lab");
function rerun(selection: Selection, user = "alex") {
  return controlReceipt({ ...observed, selection }, user);
}

test("selection preserves order, nested calls and exact request fields within server limits", () => {
  const keys = ["z/_test-2", "call", "a".repeat(128)];
  expect(parseJobs(keys.join(", "))).toEqual(keys);
  const many = Array.from({ length: 256 }, (_, i) => "key" + i);
  expect(parseJobs(many.join(","))).toEqual(many);
  for (const text of [
    "",
    " ",
    ",test",
    "test,",
    "test, test",
    "call//build",
    "a/1",
    "a".repeat(129),
    "z-z/",
    "123",
    many.join(",") + ",more",
  ])
    expect(typeof parseJobs(text)).toBe("string");
  expect(controlBody({ kind: "cancel" }, a.run_cancel_request.request_id)).toEqual(
    a.run_cancel_request,
  );
  expect(controlBody({ kind: "failed" }, a.rerun_failed_request.request_id)).toEqual(
    a.rerun_failed_request,
  );
  expect(controlBody({ kind: "jobs", jobs: ["test"] }, a.rerun_jobs_request.request_id)).toEqual(
    a.rerun_jobs_request,
  );
});

test("cancellation accepts cleanup and pre-permit invalidation but rejects ordinary terminal details", () => {
  expect(cancel.parse(a.run_cancelling)).toEqual({
    number: 1,
    status: "cancelling",
    reason: "cancel_requested",
  });
  const unmarked = structuredClone(a.run_cancelling);
  unmarked.latest_attempt.jobs[0]!.cancel_requested = false;
  expect(run.safeParse(unmarked).success).toBe(true);
  expect(cancel.safeParse(unmarked).success).toBe(false);
  for (const [status, reason, ok] of [
    ["failed", "step_failed", false],
    ["succeeded", "completed", false],
    ["pending", "queued", false],
    ["waiting", "rerun_queued", false],
    ["waiting", "waiting_for_jobs", true],
    ["invalidated", "policy_changed", false],
    ["invalidated", "cancelled_before_permit", true],
  ] as const) {
    const receipt = structuredClone(a.run_cancelling);
    receipt.latest_attempt.jobs = [];
    for (const row of [receipt, receipt.latest_attempt, receipt.attempts[0]!])
      Object.assign(row, { status, reason });
    expect(run.safeParse(receipt).success).toBe(true);
    expect(cancel.safeParse(receipt).success).toBe(ok);
  }
  expect(cancel.safeParse(a.run_reran_failed).success).toBe(false);
});

test("admission checks account, selection, attempt history and immutable run identity", () => {
  const full = rerun({ kind: "full" });
  const failed = rerun({ kind: "failed" }, "lab");
  const selected = rerun({ kind: "jobs", jobs: ["test", "call"] });
  expect(full.parse(a.run_reran_full).number).toBe(4);
  expect(selected.parse(a.run_reran_jobs).number).toBe(3);
  expect(failed.parse(a.run_reran_failed).number).toBe(2);
  expect(full.safeParse(a.run_reran_jobs).success).toBe(false);
  expect(rerun({ kind: "failed" }).safeParse(a.run_reran_failed).success).toBe(false);
  expect(selected.safeParse(a.run).success).toBe(false);
  for (const patch of [
    { id: 52 },
    { number: 2 },
    { path: ".github/workflows/other.yml" },
    { source_commit: "f".repeat(40) },
  ]) {
    const receipt = { ...a.run_reran_jobs, ...patch };
    expect(run.safeParse(receipt).success).toBe(true);
    expect(selected.safeParse(receipt).success).toBe(false);
  }
  for (const change of [
    (r: typeof a.run_reran_jobs) => {
      r.latest_attempt.jobs[0]!.job_id = "call/inner/build";
    },
    (r: typeof a.run_reran_jobs) => {
      r.latest_attempt.jobs[0]!.job_id = "test";
    },
    (r: typeof a.run_reran_jobs) => {
      Object.assign(r.latest_attempt.jobs[0]!, { reused_from: null });
    },
    (r: typeof a.run_reran_jobs) => {
      r.attempts[1]!.status = "running";
    },
    (r: typeof a.run_reran_jobs) => {
      r.attempts[2]!.id = 99;
    },
    (r: typeof a.run_reran_jobs) => {
      r.latest_attempt.trigger_kind = "automatic";
    },
    (r: typeof a.run_reran_jobs) => {
      Object.assign(r.latest_attempt, { diagnostics: [{}] });
    },
  ]) {
    const receipt = structuredClone(a.run_reran_jobs);
    change(receipt);
    expect(run.safeParse(receipt).success).toBe(true);
    expect(selected.safeParse(receipt).success).toBe(false);
  }
  const reused = structuredClone(a.run_reran_failed);
  reused.latest_attempt.jobs[0]!.status = "cancelled";
  expect(run.safeParse(reused).success).toBe(true);
  expect(failed.safeParse(reused).success).toBe(false);
});
