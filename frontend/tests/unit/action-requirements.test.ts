import { expect, test } from "bun:test";
import sample from "../../../wiki/fixtures/actions.json";
import {
  buildJobs,
  changes,
  clearTarget,
  compareText,
  explainRequire,
  MAX_REQUIRED,
  receiptFor,
  replaceTarget,
  requireBody,
  requirePath,
  requirementsPath,
  ruleFor,
  ruleRead,
  sendableBranch,
  staleRule,
  unchanged,
  validJob,
  validPath,
  type Row,
  type Rule,
} from "../../src/action-requirements";
import { Failure } from "../../src/api";
import { returnTarget, signIn } from "../../src/routes";

const ci = ".github/workflows/ci.yml";
const rows = (...pairs: [string, string][]): Row[] =>
  pairs.map(([path, job], index) => ({ key: index + 1, path, job }));
const v2: Rule = { branch: "main", version: 2, jobs: [], queue: false };
const v3 = ruleFor("main").parse(sample.required);
const v4 = ruleFor("main").parse(sample.required_queue);

test("paths and job IDs follow the server's parse rules exactly", () => {
  expect(validPath(ci)).toBe(true);
  expect(validPath(".github/workflows/ci.yml.yml")).toBe(true);
  expect(validPath(".github/workflows/a:b.yaml")).toBe(true);
  expect(validPath(".github/workflows/my ci.yml")).toBe(true);
  expect(validPath(".github/workflows/" + "😀".repeat(200) + ".yml")).toBe(true);
  // Python counts code points: 255 is the limit, whatever the UTF-16 length.
  expect(validPath(".github/workflows/" + "😀".repeat(233) + ".yml")).toBe(true);
  expect(validPath(".github/workflows/" + "😀".repeat(234) + ".yml")).toBe(false);
  for (const bad of [
    "",
    "ci.yml",
    ".github/workflows/ci.yml\r",
    ".github/workflows/c\ri.yml",
    ".github/workflows/c\ni.yml",
    ".github/workflows/sub/ci.yml",
    ".github/workflows/c\\i.yml",
    ".github/workflows/c$i.yml",
    ".github/workflows/c@i.yml",
    ".github/workflows/c\0i.yml",
    ".github/workflows/ci.json",
    " .github/workflows/ci.yml",
    ".github/workflows/ci.yml ",
    ".github/workflows/\ud800.yml",
  ])
    expect(validPath(bad)).toBe(false);
  for (const good of ["test", "_a", "call/build", "a-b/c_d/E9", "x".repeat(128)])
    expect(validJob(good)).toBe(true);
  for (const bad of ["", "9a", "-a", "a/", "/a", "a//b", "a b", "a:b", "x".repeat(129), "é"])
    expect(validJob(bad)).toBe(false);
});

test("rows build a sorted canonical list without altering, dropping or merging entries", () => {
  const built = buildJobs(
    rows(
      [ci + ".yml", "test"],
      [ci, "test"],
      [ci, "call/build"],
      [".github/workflows/a:b.yml", "lint"],
    ),
  );
  expect(built).toEqual({
    jobs: [
      { path: ".github/workflows/a:b.yml", job: "lint" },
      { path: ci, job: "call/build" },
      { path: ci, job: "test" },
      { path: ci + ".yml", job: "test" },
    ],
  });
  // The fixture's queue request lists the same canonical order.
  const fixture = buildJobs(rows([ci, "test"], [ci + ".yml", "test"], [ci, "call/build"]));
  expect("jobs" in fixture && requireBody(replaceTarget(v3, fixture.jobs, true), "x").jobs).toBe(
    sample.require_queue_request.jobs,
  );
});

test("sorting uses code points like the server, not UTF-16 units", () => {
  // U+FF5E sorts before U+1F600 by code point, but after it by UTF-16 unit.
  const a = ".github/workflows/～.yml";
  const b = ".github/workflows/😀.yml";
  expect(a < b).toBe(false);
  expect(compareText(a, b)).toBe(-1);
  const built = buildJobs(rows([b, "test"], [a, "test"]));
  expect("jobs" in built && built.jobs.map((j) => j.path)).toEqual([a, b]);
  // The receipt schema refuses the UTF-16 order.
  expect(
    ruleFor("main").safeParse({
      branch: "main",
      version: 1,
      jobs: [
        { path: b, job: "test" },
        { path: a, job: "test" },
      ],
      queue: false,
    }).success,
  ).toBe(false);
});

test("invalid, blank, duplicate and oversized lists are refused locally", () => {
  const problem = (list: Row[]) => {
    const built = buildJobs(list);
    return "problem" in built ? built.problem : null;
  };
  expect(problem([])).toMatchObject({
    field: "list",
    message: expect.stringMatching(/Clear required jobs/),
  });
  expect(problem(rows(["", "test"]))).toMatchObject({ key: 1, field: "path" });
  expect(problem(rows([ci, ""]))).toMatchObject({ key: 1, field: "job" });
  expect(problem(rows([ci + "\r", "test"]))).toMatchObject({ field: "path" });
  expect(problem(rows([ci, "test\r"]))).toMatchObject({ field: "job" });
  expect(problem(rows([ci, "test"], [ci, "bad key"]))).toMatchObject({ key: 2, field: "job" });
  expect(problem(rows([ci, "test"], [ci, "test"]))).toMatchObject({
    key: 2,
    field: "job",
    message: expect.stringMatching(/repeats/),
  });
  const many = Array.from(
    { length: MAX_REQUIRED + 1 },
    (_, i) => [ci, "j" + i] as [string, string],
  );
  expect(problem(rows(...many.slice(0, MAX_REQUIRED)))).toBeNull();
  expect(problem(rows(...many))).toMatchObject({
    field: "list",
    message: expect.stringMatching(/16/),
  });
});

test("requests carry exactly the documented string fields", () => {
  const built = buildJobs(rows([ci, "test"], [ci, "lint"]));
  if (!("jobs" in built)) throw new Error("expected jobs");
  const target = replaceTarget(v2, built.jobs, false);
  const body = requireBody(target, sample.require_request.request_id);
  expect(body).toEqual(sample.require_request);
  expect(Object.keys(body)).toEqual(Object.keys(sample.require_request));
  expect(Object.values(body).every((value) => typeof value === "string")).toBe(true);
  const cleared = requireBody(clearTarget(v4), sample.require_clear_request.request_id);
  expect(cleared).toEqual(sample.require_clear_request);
  expect(() => replaceTarget(v2, [], false)).toThrow();
  expect(requirePath("/repos/7")).toBe("/repos/7/actions/required_jobs");
});

test("branch names are encoded for the read and checked before sending", () => {
  expect(requirementsPath("/repos/7", "main")).toBe("/repos/7/actions/required_jobs?branch=main");
  expect(requirementsPath("/repos/7", "feat/a+b c&d=é#%")).toBe(
    "/repos/7/actions/required_jobs?branch=feat%2Fa%2Bb%20c%26d%3D%C3%A9%23%25",
  );
  expect(sendableBranch("feat/x")).toBe(true);
  expect(sendableBranch("é".repeat(127))).toBe(true);
  expect(sendableBranch("é".repeat(128))).toBe(false);
  for (const bad of ["", "a\nb", "a\0b", "a\x7fb", "\udc00"])
    expect(sendableBranch(bad)).toBe(false);
});

test("reads check branch identity, exact shape, types, order and the queue invariant", () => {
  const schema = ruleFor("main");
  expect(schema.safeParse(sample.required).success).toBe(true);
  expect(schema.safeParse(sample.required_queue).success).toBe(true);
  expect(schema.safeParse(sample.required_cleared).success).toBe(true);
  expect(ruleFor("dev").safeParse(sample.required).success).toBe(false);
  for (const bad of [
    { ...sample.required, extra: 1 },
    { ...sample.required, version: "3" },
    { ...sample.required, version: -1 },
    { ...sample.required, version: 1.5 },
    { ...sample.required, version: 2 ** 53 },
    { ...sample.required, queue: "false" },
    { ...sample.required_cleared, queue: true },
    { ...sample.required, jobs: [...sample.required.jobs].reverse() },
    { ...sample.required, jobs: [sample.required.jobs[0], sample.required.jobs[0]] },
    { ...sample.required, jobs: [{ path: ci, job: "test", extra: 1 }] },
    { ...sample.required, jobs: [{ path: ci, job: "bad key" }] },
    { ...sample.required, jobs: [{ path: "ci.yml", job: "test" }] },
    {
      ...sample.required,
      jobs: Array.from({ length: 17 }, (_, i) => ({
        path: ci,
        job: "j" + String(i).padStart(2, "0"),
      })),
    },
    { branch: "main", version: 3, jobs: [] },
  ])
    expect(schema.safeParse(bad).success).toBe(false);
  // A server from before queue checks reads as legacy and offers no change.
  expect(ruleRead("main").parse({ branch: "main", version: 3, jobs: [] })).toEqual({
    kind: "legacy",
    branch: "main",
  });
  expect(ruleRead("main").parse(sample.required)).toMatchObject({ kind: "current", version: 3 });
  expect(ruleRead("dev").safeParse({ branch: "main", version: 3, jobs: [] }).success).toBe(false);
});

test("a receipt must echo the exact target at the next version, or the same one for a no-op", () => {
  const built = buildJobs(rows([ci, "test"], [ci, "lint"]));
  if (!("jobs" in built)) throw new Error("expected jobs");
  const target = replaceTarget(v2, built.jobs, false);
  expect(unchanged(target)).toBe(false);
  expect(receiptFor(target).safeParse(sample.required).success).toBe(true);
  for (const bad of [
    { ...sample.required, version: 2 },
    { ...sample.required, version: 4 },
    { ...sample.required, queue: true },
    { ...sample.required, branch: "dev" },
    { ...sample.required, jobs: sample.required.jobs.slice(1) },
    {
      ...sample.required,
      jobs: [
        { path: ci, job: "lint" },
        { path: ci, job: "tests" },
      ],
    },
  ])
    expect(receiptFor(target).safeParse(bad).success).toBe(false);
  // A no-op keeps the reviewed version.
  const same = replaceTarget(v3, v3.jobs, false);
  expect(unchanged(same)).toBe(true);
  expect(receiptFor(same).safeParse(sample.required).success).toBe(true);
  expect(receiptFor(same).safeParse({ ...sample.required, version: 4 }).success).toBe(false);
  // Queue on and clear.
  const queued = buildJobs(rows([ci, "call/build"], [ci, "test"], [ci + ".yml", "test"]));
  if (!("jobs" in queued)) throw new Error("expected jobs");
  expect(
    receiptFor(replaceTarget(v3, queued.jobs, true)).safeParse(sample.required_queue).success,
  ).toBe(true);
  expect(receiptFor(clearTarget(v4)).safeParse(sample.required_cleared).success).toBe(true);
  expect(
    receiptFor(clearTarget(v4)).safeParse({ ...sample.required_cleared, queue: true }).success,
  ).toBe(false);
});

test("changes list additions, removals and unchanged jobs", () => {
  expect(changes(v3.jobs, v4.jobs)).toEqual({
    added: [
      { path: ci, job: "call/build" },
      { path: ci + ".yml", job: "test" },
    ],
    removed: [{ path: ci, job: "lint" }],
    kept: [{ path: ci, job: "test" }],
  });
});

test("guidance separates unknown outcomes, stale rules and server validation", () => {
  const target = replaceTarget(v2, v3.jobs, false);
  const unknown = new Failure("bad_response", "x", true);
  expect(explainRequire(unknown, target)).toContain("may or may not have been recorded");
  expect(explainRequire(new Failure("network", "Could not reach the server.", true), target)).toBe(
    "Could not reach the server. The change may or may not have been recorded.",
  );
  const changed = new Failure("policy_changed", sample.rule_changed.detail, false, 409);
  expect(staleRule(changed)).toBe(true);
  expect(explainRequire(changed, target)).toContain("version 2");
  expect(explainRequire(changed, target)).toContain("nothing was saved");
  const unprotected = new Failure("invalid_input", sample.required_unprotected.detail, false, 400);
  expect(explainRequire(unprotected, target)).toBe(
    "The server refused the change: Only a protected branch can require Actions jobs. Nothing was saved.",
  );
  expect(explainRequire(new Failure("csrf_failed", "x", false, 403), target, true)).toContain(
    "Retry after the session refreshes",
  );
  expect(
    explainRequire(new Failure("rate_limited", "Too many attempts.", false, 429), target),
  ).toBe("Too many attempts. Nothing was changed by this attempt.");
  expect(explainRequire(new Failure("not_found", "x", false, 404), target)).toContain(
    "cannot change required Actions jobs",
  );
});

test("sign-in returns to the requirements page", () => {
  const path = "/repos/7/actions/requirements";
  expect(returnTarget("?next=" + encodeURIComponent(path))).toBe(path);
  expect(signIn({ pathname: path, search: "" })).toBe("/login?next=" + encodeURIComponent(path));
  expect(returnTarget("?next=" + encodeURIComponent("/repos/7/actions/requirements/x"))).toBe("/");
  expect(returnTarget("?next=" + encodeURIComponent("/repos/7/actions/13/dispatch"))).toBe(
    "/repos/7/actions/13/dispatch",
  );
});
