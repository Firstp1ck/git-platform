import { expect, test } from "bun:test";
import sample from "../../../wiki/fixtures/actions.json";
import {
  consistentPage,
  elapsed,
  formatDuration,
  matchReviews,
  pendingReviews,
  run,
  runDetail,
  runsPage,
  waitingForReview,
  type Run,
} from "../../src/action-runs";
import { returnTarget, signIn } from "../../src/routes";

const clone = <T>(value: T): T => structuredClone(value);
const reviewed = () => {
  const data: any = clone(sample.run);
  const cell = data.latest_attempt.jobs[2];
  cell.reason = "environment_pending";
  return data;
};
const review = {
  id: 5,
  environment: "production",
  job_id: "test",
  job_name: "test (linux)",
  matrix_key: '000:{"os":"linux"}',
  wait_timer_ends_at: null,
  expires_at: "2027-01-16T11:00:00.125Z",
  current_user_can_approve: false,
};

test("shared list, detail, empty, cancelling and rerun examples parse", () => {
  const page = runsPage.parse(sample.runs);
  expect(page.items.map((r) => r.id)).toEqual([53, 52, 51]);
  expect(consistentPage(page, null)).toBe(true);
  expect(consistentPage(runsPage.parse(sample.runs_empty), 9)).toBe(true);
  const detail = run.parse(sample.run);
  expect(detail.latest_attempt!.jobs.map((j) => j.reused_from)).toEqual([101, 102, null, null]);
  expect(run.parse(sample.run_cancelling).latest_attempt!.jobs[0]!.cancel_requested).toBe(true);
  expect(run.parse(sample.run_reran_jobs).attempt_count).toBe(3);
  // A rejected admission records no policy.
  expect(page.items[0]!.latest_attempt!.policy_id).toBeNull();
});

test("input and step output values are replaced by counts", () => {
  const page = runsPage.parse(sample.runs);
  const text = JSON.stringify(page) + JSON.stringify(run.parse(sample.run));
  expect(text).not.toContain("step-output-value-3b9e");
  expect(text).not.toContain("ping");
  expect(text).not.toContain('"inputs"');
  expect(text).not.toContain('"outputs"');
  expect(page.items[0]!.latest_attempt!.input_count).toBe(3);
  expect(run.parse(sample.run).latest_attempt!.jobs[0]!.steps[0]!.output_count).toBe(1);
});

test("malformed runs are refused whole", () => {
  const bad: ((r: any) => void)[] = [
    (r) => (r.path = "ci.yml"),
    (r) => (r.source_commit = "5".repeat(39)),
    (r) => (r.created_at = "yesterday"),
    (r) => (r.status = "queued"),
    (r) => (r.status = "failed"),
    (r) => (r.reason = "x".repeat(65)),
    (r) => (r.attempt_count = 3),
    (r) => {
      r.attempts = [];
      r.attempt_count = 0;
    },
    (r) => r.attempts.reverse(),
    (r) => (r.attempts[1].id = r.attempts[0].id),
    (r) => (r.attempts[0].created_at = "2026-12-17T11:00:01Z"),
    (r) => (r.latest_attempt.actor = "Alex"),
    (r) => (r.latest_attempt.trigger_kind = "rerun"),
    (r) => (r.latest_attempt.policy_version = null),
    (r) => (r.latest_attempt.inputs = []),
    (r) => (r.latest_attempt.jobs[0].status = "queued"),
    (r) => (r.latest_attempt.jobs[0].conclusion = "neutral"),
    (r) => r.latest_attempt.jobs.reverse(),
    (r) => (r.latest_attempt.jobs[3].matrix_key = r.latest_attempt.jobs[2].matrix_key),
    (r) => (r.latest_attempt.jobs[2].reused_from = 104),
    (r) => (r.latest_attempt.jobs[2].reused_from = 1),
    (r) => (r.latest_attempt.jobs[0].logs_expired = true),
    (r) => (r.latest_attempt.jobs[1].cleanup_verified = true),
    (r) => (r.latest_attempt.jobs[0].name = ""),
    (r) => (r.latest_attempt.jobs[0].steps[0].phase = "deploy"),
    (r) => (r.latest_attempt.jobs[0].steps[1].ordinal = 1),
    (r) => r.latest_attempt.jobs[0].steps.reverse(),
    (r) => (r.latest_attempt.jobs[0].steps[0].name = "bad\u0000name"),
    (r) => (r.latest_attempt.jobs[0].steps[0].outputs = null),
    (r) => (r.latest_attempt.jobs[0].steps[0].exit_code = 0.5),
  ];
  for (const change of bad) {
    const copy = clone(sample.run);
    change(copy);
    expect(run.safeParse(copy).success).toBe(false);
  }
});

test("valid gaps and long identities are accepted", () => {
  const copy: any = clone(sample.run);
  const long = "s".repeat(500);
  copy.latest_attempt.jobs[0].steps[0].step_id = long;
  copy.latest_attempt.jobs[0].steps[0].name = "Ünïcode ".repeat(80);
  copy.latest_attempt.jobs[0].steps[1].name = "";
  copy.latest_attempt.jobs[0].runner_label = "";
  copy.latest_attempt.jobs[0].call_path = ".github/workflows/reusable.yml@build";
  expect(run.parse(copy).latest_attempt!.jobs[0]!.steps[0]!.step_id).toBe(long);
  // A run whose admission produced no attempt is consistent only as an empty rejection.
  const none: any = { ...clone(sample.run), latest_attempt: null, attempts: [], attempt_count: 0 };
  expect(run.safeParse({ ...none, status: "rejected", reason: "" }).success).toBe(true);
  expect(run.safeParse({ ...none, status: "rejected", reason: "x" }).success).toBe(false);
  expect(run.safeParse({ ...none, status: "waiting", reason: "" }).success).toBe(false);
});

test("pages must stay below the cursor, newest first, with next naming their last row", () => {
  const page = runsPage.parse(sample.runs);
  expect(consistentPage(page, 54)).toBe(true);
  expect(consistentPage(page, 53)).toBe(false);
  expect(consistentPage({ ...page, next: 51 }, null)).toBe(true);
  expect(consistentPage({ ...page, next: 52 }, null)).toBe(false);
  expect(consistentPage({ items: [], next: 4 }, null)).toBe(false);
  const swapped = { ...page, items: [page.items[1]!, page.items[0]!, page.items[2]!] };
  expect(consistentPage(swapped, null)).toBe(false);
  const renumbered = { ...page, items: [page.items[0]!, { ...page.items[1]!, number: 3 }] };
  expect(consistentPage(renumbered, null)).toBe(false);
  const tooMany = { items: Array.from({ length: 51 }, () => sample.runs.items[0]), next: null };
  expect(runsPage.safeParse(tooMany).success).toBe(false);
});

test("reviews attach only to the current attempt's waiting job", () => {
  const detail: Run = run.parse(reviewed());
  expect(waitingForReview(detail.latest_attempt).map((j) => j.id)).toEqual([105]);
  const listed = pendingReviews.parse({ run_id: 51, attempt: 2, items: [review] });
  expect(
    matchReviews(detail, listed)!
      .get(105)!
      .map((r) => r.id),
  ).toEqual([5]);
  expect(matchReviews(detail, { ...listed, attempt: 1 })).toBeNull();
  expect(matchReviews(detail, { ...listed, run_id: 52 })).toBeNull();
  const other = { ...listed, items: [{ ...review, matrix_key: '001:{"os":"bsd"}' }] };
  expect(matchReviews(detail, other)!.size).toBe(0);
  // Two waiting jobs with the same key in different calls leave the review unattached.
  const twin: any = reviewed();
  twin.latest_attempt.jobs[3] = {
    ...twin.latest_attempt.jobs[2],
    id: 106,
    call_path: ".github/workflows/reusable.yml@x",
  };
  expect(matchReviews(run.parse(twin), listed)!.size).toBe(0);
  expect(
    pendingReviews.safeParse({ run_id: 51, attempt: 2, items: [review, review] }).success,
  ).toBe(false);
  expect(
    pendingReviews.safeParse({ ...listed, items: [{ ...review, expires_at: null }] }).success,
  ).toBe(false);
});

test("durations need both recorded times in order", () => {
  expect(elapsed(null, "2026-12-17T11:00:00Z")).toBeNull();
  expect(elapsed("2026-12-17T11:00:01Z", "2026-12-17T11:00:00Z")).toBeNull();
  expect(elapsed("2026-12-17T11:00:00Z", "2026-12-17T11:00:00.250Z")).toBe(250);
  expect(formatDuration(250)).toBe("250 ms");
  expect(formatDuration(1500)).toBe("1.5 s");
  expect(formatDuration(2000)).toBe("2 s");
  expect(formatDuration(125_000)).toBe("2 min 5 s");
  expect(formatDuration(3_780_000)).toBe("1 h 3 min");
});

test("sign-in returns to Actions run pages with their cursor", () => {
  expect(returnTarget("?next=" + encodeURIComponent("/repos/7/actions/runs?before=52"))).toBe(
    "/repos/7/actions/runs?before=52",
  );
  expect(returnTarget("?next=" + encodeURIComponent("/repos/7/actions/runs/51?before=52"))).toBe(
    "/repos/7/actions/runs/51?before=52",
  );
  expect(returnTarget("?next=" + encodeURIComponent("/repos/7/actions/runs/0"))).toBe("/");
  expect(returnTarget("?next=" + encodeURIComponent("/repos/7/actions/runs/51/jobs"))).toBe("/");
  expect(signIn({ pathname: "/repos/7/actions/runs/51", search: "?before=52" })).toBe(
    "/login?next=" + encodeURIComponent("/repos/7/actions/runs/51?before=52"),
  );
});

test("only detail reads retain masked annotation fields for available published jobs", () => {
  const data: any = clone(sample.run);
  const job = data.latest_attempt.jobs[0];
  const command = {
    level: "error",
    title: "***",
    message: "",
    file: "",
    line: "***",
    col: "4",
  } as const;
  const matcher = {
    level: "warning",
    message: "reported ***",
    file: "***",
    line: "",
    col: "",
  } as const;
  const records = [
    command,
    { ...matcher, matcher: "sensitive-owner", extra: "sensitive-extra" },
    { level: "notice", message: "minimal" },
  ];
  job.steps[0].outputs = { "sensitive-name": "sensitive-value", _annotations: records };
  const detail = () => runDetail.parse(data).latest_attempt!.jobs[0]!.steps[0]!;
  expect(detail().annotations).toEqual([command, matcher, { level: "notice", message: "minimal" }]);
  expect(detail().output_count).toBe(1);
  expect(JSON.stringify(runDetail.parse(data))).not.toMatch(/sensitive|ping/);
  for (const parsed of [run.parse(data), runsPage.parse({ items: [data], next: null }).items[0]!]) {
    expect(JSON.stringify(parsed)).not.toMatch(/reported|sensitive|minimal/);
    expect(parsed.latest_attempt!.jobs[0]!.steps[0]!.output_count).toBe(1);
  }
  job.logs_available = false;
  job.logs_expired = true;
  expect(detail().annotations).toBeUndefined();
  job.logs_expired = false;
  job.published_at = null;
  expect(detail().annotations).toBeUndefined();
});

test("malformed collections fail locally and empty collections stay quiet", () => {
  const data: any = clone(sample.run);
  const steps = data.latest_attempt.jobs[0].steps;
  const valid = { level: "notice", message: "kept" } as const;
  steps[1].outputs = { _annotations: [valid] };
  for (const invalid of [
    null,
    {},
    "bad",
    [null],
    [{ level: "debug", message: "bad" }],
    [{ level: "error" }],
    [{ ...valid, line: 5 }],
    [{ ...valid, title: "\ud800" }],
    [{ ...valid, message: "discard" }, 42],
  ]) {
    steps[0].outputs = { _annotations: invalid };
    const parsed = runDetail.parse(data).latest_attempt!.jobs[0]!.steps;
    expect(parsed[0]!.annotations).toBeNull();
    expect(parsed[0]!.output_count).toBe(0);
    expect(parsed[1]!.annotations).toEqual([valid]);
    expect(JSON.stringify(parsed)).not.toContain("discard");
  }
  for (const outputs of [{}, { _annotations: [] }]) {
    steps[0].outputs = outputs;
    expect(runDetail.parse(data).latest_attempt!.jobs[0]!.steps[0]!.annotations).toBeUndefined();
  }
});
