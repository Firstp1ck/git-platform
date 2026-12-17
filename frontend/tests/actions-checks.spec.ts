import { expect, test, type Route } from "@playwright/test";
import s from "../../wiki/fixtures/landing.json" with { type: "json" };
import f from "../../wiki/fixtures/responses.json" with { type: "json" };
import { failure, fits, open, pull, repo } from "./fixtures";

const tab = pull + "?tab=merge";
const path = pull + "/required_jobs";
const mock = (json: unknown) => (route: Route) => route.fulfill({ json });
const success = { matrix_key: '000:{"n":1}', status: "succeeded", conclusion: "success" };
const job = {
  path: ".github/workflows/" + "build".repeat(36) + ".yaml",
  job: "call/" + "test".repeat(30),
  status: "success",
  reason: "",
  run_id: 76,
  attempt_number: 2,
  cells: [success],
};
const snapshot = {
  generation: s.review.generation,
  revision: s.review.revision,
  items: [job],
  queue: null,
};
const queue = {
  attempt_id: s.waiting.id,
  commit: "b".repeat(40),
  ref: "refs/heads/gh-readonly-queue/main/pr-42-" + s.waiting.head_oid,
  items: [
    {
      ...job,
      run_id: 81,
      attempt_number: 1,
      status: "failure",
      reason: "step_failed",
      cells: [success, { matrix_key: '001:{"n":2}', status: "failed", conclusion: "failure" }],
    },
  ],
};
const waiting = { ...s.review, attempt: s.waiting, blockers: ["active_attempt"] };

test("separates pull and queue verdicts and inspects cells by keyboard without writes", async ({
  page,
}) => {
  const reads: string[] = [];
  await open(page, tab, {
    [pull + "/review"]: mock(waiting),
    [path]: (r) => {
      reads.push(r.request().method());
      return r.fulfill({ json: { ...snapshot, queue } });
    },
  });
  const section = page.getByRole("region", { name: "Required Actions jobs" });
  await expect(section).toBeVisible();
  await expect(section.getByText(job.path, { exact: true })).toHaveCount(2);
  await expect(section.getByText(job.job, { exact: true })).toHaveCount(2);
  await expect(section.getByText("success", { exact: true })).toBeVisible();
  await expect(section.getByText("failure", { exact: true })).toBeVisible();
  await expect(section).toContainText("step_failed");
  await expect(section).toContainText("Merge attempt #23");
  await expect(section).toContainText(queue.ref);
  await expect(section).toContainText(queue.commit);
  await expect(section).toContainText("Observed attempt 2");
  await expect(section.getByRole("link", { name: "Run ID 76", exact: true })).toHaveAttribute(
    "href",
    repo + "/actions/runs/76",
  );
  await section.getByRole("link", { name: "Run ID 81", exact: true }).focus();
  await page.keyboard.press("Tab");
  const disclosure = section.getByText("2 cells");
  await expect(disclosure).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(section.getByText('001:{"n":2}')).toBeVisible();
  await expect(section).toContainText("failed · conclusion failure");
  await expect(section).toContainText("succeeded · conclusion success");
  await page.setViewportSize({ width: 320, height: 780 });
  for (const colorScheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme });
    await fits(page);
    expect(await section.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
  }
  expect(reads).toEqual(["GET"]);
});

test("refresh separates pending events, missing jobs and changed policies from empty rules", async ({
  page,
}) => {
  const absent = { ...job, run_id: null, attempt_number: null, cells: [] };
  let json: unknown = {
    ...snapshot,
    queue: { ...queue, items: [{ ...absent, status: "pending", reason: "event_pending" }] },
  };
  await open(page, tab, { [path]: (r) => r.fulfill({ json }), [pull + "/review"]: mock(waiting) });
  const section = page.getByRole("region", { name: "Required Actions jobs" });
  const refresh = page.getByRole("button", { name: "Refresh review" });
  await expect(section.getByText("event_pending")).toBeVisible();
  await expect(section.getByRole("link")).toHaveCount(1);
  json = { ...snapshot, items: [{ ...absent, status: "missing", reason: "no_run_for_revision" }] };
  await refresh.click();
  await expect(section.getByText("no_run_for_revision")).toBeVisible();
  await expect(section.getByRole("link")).toHaveCount(0);
  await expect(section.getByText("Queue candidate")).toHaveCount(0);
  json = { ...snapshot, items: [{ ...job, status: "stale", reason: "policy_changed" }] };
  await refresh.click();
  await expect(section.getByText("policy_changed")).toBeVisible();
  await expect(section.getByText("stale")).toBeVisible();
  json = { ...snapshot, items: [] };
  await refresh.click();
  await expect(section).toContainText("No Actions jobs required.");
});

test("stale, malformed, legacy and failed reads leave the public blocker and other checks alone", async ({
  page,
}) => {
  let response = mock({ ...snapshot, queue });
  await open(page, tab, {
    [path]: (r) => response(r),
    [pull + "/review"]: mock({ ...s.review, blockers: ["checks_required"] }),
  });
  const section = page.getByRole("region", { name: "Required Actions jobs" });
  await expect(section.getByRole("status")).toContainText("do not match");
  for (const [next, message] of [
    [mock({ ...snapshot, items: [{ ...job, cells: [] }] }), "Invalid Actions job results"],
    [(r: Route) => failure(r, 404, "not_found"), "unavailable on this server"],
    [(r: Route) => failure(r, 503, "busy"), "Could not load required Actions jobs"],
  ] as const) {
    response = next;
    await page.getByRole("button", { name: "Refresh review" }).click();
    await expect(section).toContainText(message);
    await expect(section.getByRole("link")).toHaveCount(0);
    await expect(section).not.toContainText("No Actions jobs required.");
    await expect(page.getByText("Required manual checks")).toBeVisible();
    await expect(page.getByText("No runner checks required.")).toBeVisible();
    await expect(page.getByText(/All required checks must pass/)).toBeVisible();
  }
});

test("late private results cannot return after refresh or access denial", async ({ page }) => {
  let reads = 0;
  const held = Promise.withResolvers<void>();
  const done = Promise.withResolvers<void>();
  await open(page, tab, {
    [path]: async (r) => {
      reads++;
      if (reads === 1) {
        await held.promise;
        await r.fulfill({ json: snapshot });
        done.resolve();
      } else if (reads === 2) await r.fulfill({ json: { ...snapshot, items: [] } });
      else if (reads === 3) await r.fulfill({ json: snapshot });
      else await failure(r, 403, "forbidden");
    },
  });
  await expect.poll(() => reads).toBe(1);
  const refresh = page.getByRole("button", { name: "Refresh review" });
  await refresh.click();
  await expect(page.getByText("No Actions jobs required.")).toBeVisible();
  held.resolve();
  await done.promise;
  await expect(page.getByText(job.path)).toHaveCount(0);
  await refresh.click();
  await expect(page.getByText(job.path)).toBeVisible();
  await refresh.click();
  await expect.poll(() => reads).toBe(4);
  await expect(page.getByRole("heading", { name: "Required Actions jobs" })).toHaveCount(0);
  await expect(page.getByText(job.path)).toHaveCount(0);
  await expect(page.getByText("Required manual checks")).toBeVisible();
  await expect(page.getByRole("heading", { name: "Required runner checks" })).toHaveCount(0);
});

test("guests and signed-in visitors never request private details", async ({ page }) => {
  let reads = 0;
  let signed = false;
  await open(page, tab, {
    "/session": (r) => r.fulfill({ json: signed ? f.session : f.logout }),
    [repo]: mock({
      ...f.repo,
      visibility: "public",
      role: "visitor",
      can_push: false,
      can_administer: false,
      can_collaborate: false,
    }),
    [path]: (r) => {
      reads++;
      return r.fulfill({ json: snapshot });
    },
  });
  for (const user of [false, true]) {
    signed = user;
    if (signed) await page.reload();
    await expect(page.getByText("Required manual checks")).toBeVisible();
    await expect(page.getByRole("heading", { name: "Required Actions jobs" })).toHaveCount(0);
  }
  expect(reads).toBe(0);
});

test("a reader loses details while access is being checked and on review failure", async ({
  page,
}) => {
  const permissions = Promise.withResolvers<void>();
  let refreshing = false;
  let reads = 0;
  await open(page, tab, {
    [repo]: async (r) => {
      if (refreshing) await permissions.promise;
      await r.fulfill({
        json: { ...f.repo, role: "reader", can_push: false, can_administer: false },
      });
    },
    [path]: (r) => {
      reads++;
      return r.fulfill({ json: snapshot });
    },
    [pull + "/review"]: (r) =>
      refreshing ? failure(r, 503, "busy") : r.fulfill({ json: s.review }),
  });
  await expect(page.getByText(job.path)).toBeVisible();
  refreshing = true;
  await page.getByRole("button", { name: "Refresh review" }).click();
  await expect(page.getByText("Checking permissions")).toBeVisible();
  await expect(page.getByText(job.path)).toHaveCount(0);
  permissions.resolve();
  await expect(page.getByText("Checking permissions")).toHaveCount(0);
  await expect(page.getByText(/Could not refresh the review/)).toBeVisible();
  await expect(page.getByText(job.path)).toHaveCount(0);
  expect(reads).toBe(1);
});

test("a stored carriage return is visible as escaped text alongside other checks", async ({
  page,
}) => {
  const unusual = { ...job, path: ".github/workflows/c\ri.yml", run_id: 84 };
  await open(page, tab, { [path]: mock({ ...snapshot, items: [job, unusual] }) });
  const section = page.getByRole("region", { name: "Required Actions jobs" });
  await expect(section.getByText(".github/workflows/c\\u000di.yml", { exact: true })).toBeVisible();
  await expect(section.getByText(job.path, { exact: true })).toBeVisible();
  await expect(section.getByRole("link", { name: "Run ID 84" })).toHaveAttribute(
    "href",
    repo + "/actions/runs/84",
  );
});
