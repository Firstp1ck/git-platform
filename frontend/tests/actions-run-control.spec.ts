import { expect, test, type Page, type Route } from "@playwright/test";
import a from "../../wiki/fixtures/actions.json" with { type: "json" };
import f from "../../wiki/fixtures/responses.json" with { type: "json" };
import { open, repo, fits, failure } from "./fixtures";

const path = repo + "/actions/runs/51";
const button = (page: Page, name: string) => page.getByRole("button", { name, exact: true });
const mock = (json: unknown) => (r: Route) => r.fulfill({ json });
const uuid = expect.stringMatching(
  /^[\da-f]{8}-[\da-f]{4}-4[\da-f]{3}-[89ab][\da-f]{3}-[\da-f]{12}$/,
);

test("a writer reviews cancellation by keyboard and recovers the original receipt after a newer attempt", async ({
  page,
}) => {
  const posts: string[] = [];
  let current: unknown = a.run_cancelling;
  await open(page, path, {
    [path]: (r) => r.fulfill({ json: current }),
    [path + "/cancel"]: async (r, q) => {
      expect(q.size).toBe(0);
      posts.push(r.request().postData()!);
      if (posts.length === 1) return r.abort();
      await r.fulfill({ json: a.run_cancelling });
    },
  });
  const review = button(page, "Cancel run");
  await expect(review).toBeVisible();
  await review.focus();
  await page.keyboard.press("Enter");
  await expect(button(page, "Cancel")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(review).toBeFocused();
  expect(posts).toHaveLength(0);
  await review.click();
  await button(page, "Confirm cancellation").click();
  const retry = button(page, "Retry original request");
  await expect(retry).toBeVisible();
  expect(JSON.parse(posts[0]!)).toEqual({ request_id: uuid });
  await page.getByRole("link", { name: "Back to Actions runs" }).click();
  await button(page, "Stay").click();
  current = a.run;
  await button(page, "Refresh run").click();
  await expect(page.locator(".action-job")).toHaveCount(4);
  expect(posts).toHaveLength(1);
  await retry.click();
  await expect(page.getByText(/Recorded attempt 1 · cancelling/)).toBeVisible();
  await expect(page.locator(".action-job")).toHaveCount(4);
  expect(posts).toEqual([posts[0], posts[0]]);
});

function finished(run: typeof a.run | typeof a.run_cancelling) {
  const data = structuredClone(run);
  data.status = data.latest_attempt.status = data.attempts[0]!.status = "cancelled";
  data.reason = data.latest_attempt.reason = data.attempts[0]!.reason = "cancelled";
  for (const job of data.latest_attempt.jobs)
    if (["waiting", "cancelling"].includes(job.status)) job.status = "cancelled";
  return data;
}
const reader = { ...f.repo, role: "reader", can_push: false, can_administer: false };

test("readers can inspect jobs without controls", async ({ page }) => {
  await open(page, path, { [repo]: mock(reader), [path]: mock(a.run) });
  await expect(page.locator(".action-job")).toHaveCount(4);
  await expect(button(page, "Cancel run")).toHaveCount(0);
  await expect(button(page, "Review rerun")).toHaveCount(0);
});

test("a writer without a request ID generator can still inspect the run", async ({ page }) => {
  await page.addInitScript(() => Object.defineProperty(crypto, "randomUUID", { value: undefined }));
  const errors: Error[] = [];
  const writes: string[] = [];
  page.on("pageerror", (error) => errors.push(error));
  page.on("request", (request) => {
    if (request.method() === "POST") writes.push(request.url());
  });
  async function expectReadOnly() {
    await expect(page.locator(".action-job")).toHaveCount(4);
    await expect(page.getByText(/HTTPS or on loopback/)).toBeVisible();
    await expect(button(page, "Cancel run")).toHaveCount(0);
    await expect(button(page, "Review rerun")).toHaveCount(0);
  }
  let current: unknown = a.run;
  await open(page, path, { [path]: (route) => route.fulfill({ json: current }) });
  await expectReadOnly();
  current = finished(a.run);
  await page.reload();
  await expectReadOnly();
  expect(errors).toEqual([]);
  expect(writes).toEqual([]);
});

test("ordered partial rerun survives malformed receipt, transient read and throttled replay", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 780 });
  await page.emulateMedia({ colorScheme: "dark" });
  let unavailable = false;
  const posts: string[] = [];
  const receipt = structuredClone(a.run_reran_jobs);
  receipt.latest_attempt.triggering_actor = "lab";
  await open(page, path, {
    [path]: (r) =>
      unavailable
        ? failure(r, 503, "private-read-detail")
        : r.fulfill({ json: posts.length > 1 ? receipt : finished(a.run) }),
    [path + "/rerun"]: async (r, q) => {
      expect(q.size).toBe(0);
      posts.push(r.request().postData()!);
      if (posts.length === 1) return r.fulfill({ json: a.run_reran_jobs });
      if (posts.length === 2) return failure(r, 429, "private-throttle-detail");
      return r.fulfill({ json: receipt });
    },
  });
  await page.getByLabel("Rerun scope").selectOption("jobs");
  const field = page.getByLabel("Job or call keys");
  const review = button(page, "Review rerun");
  for (const value of ["", "test,test", "test,", "42", "call//build"]) {
    await field.fill(value);
    await review.click();
    await expect(field).toBeFocused();
    await expect(field).toHaveAttribute("aria-invalid", "true");
  }
  const keys = ["test", "call/build", "_lint"];
  await field.fill(keys.join(", "));
  await field.press("Enter");
  await expect(button(page, "Confirm rerun")).toHaveCount(0);
  await review.click();
  const confirmation = page.getByRole("region", { name: "Rerun workflow?" });
  for (const text of [
    "Run #1",
    "ID 51",
    "observed attempt 2",
    a.run.path,
    a.run.source_commit,
    keys.join(", "),
    "matrix cells",
    "dependent jobs",
    "latest attempt",
  ])
    await expect(confirmation).toContainText(text);
  await fits(page);
  expect(posts).toHaveLength(0);
  await button(page, "Confirm rerun").click();
  const retry = button(page, "Retry original request");
  await expect(retry).toBeVisible();
  await fits(page);
  expect(JSON.parse(posts[0]!)).toEqual({ jobs: keys, request_id: uuid });
  unavailable = true;
  await button(page, "Refresh run").click();
  await expect(page.getByText("Could not load the run.")).toBeVisible();
  await expect(page.locator("body")).not.toContainText("private-read-detail");
  await retry.click();
  await expect(retry).toBeVisible();
  unavailable = false;
  await button(page, "Refresh run").click();
  await expect(page.locator(".action-job")).toHaveCount(2);
  await expect(button(page, "Cancel run")).toHaveCount(0);
  await retry.click();
  await expect(page.getByText("Rerun admitted")).toBeVisible();
  expect(posts).toEqual([posts[0], posts[0], posts[0]]);
  expect(page.url()).not.toContain("call");
  const storage = await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]));
  for (const value of [
    "call/build",
    JSON.parse(posts[0]!).request_id,
    "step-output-value-3b9e",
    "private-throttle-detail",
  ]) {
    expect(storage).not.toContain(value);
    expect(page.url()).not.toContain(value);
  }
  await expect(page.locator("body")).not.toContainText("step-output-value-3b9e");
  await expect(page.locator("body")).not.toContainText("private-throttle-detail");
});

test("a refused failed-job rerun stays partial until the writer explicitly chooses whole", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 780 });
  await page.emulateMedia({ colorScheme: "light" });
  const posts: { request_id: string }[] = [];
  const receipt = structuredClone(a.run_reran_full);
  receipt.latest_attempt.triggering_actor = "lab";
  await open(page, path, {
    [path]: mock(finished(a.run_cancelling)),
    [path + "/rerun"]: async (r) => {
      posts.push(r.request().postDataJSON());
      if (posts.length === 1)
        return r.fulfill({
          status: 409,
          json: { code: "actions_rerun_requires_full", detail: "private-server-detail" },
        });
      return r.fulfill({ json: receipt });
    },
  });
  const scope = page.getByLabel("Rerun scope");
  await scope.selectOption("failed");
  await button(page, "Review rerun").click();
  await fits(page);
  await button(page, "Confirm rerun").click();
  await expect(page.getByText(/requires a whole rerun/)).toBeVisible();
  await expect(page.locator("body")).not.toContainText("private-server-detail");
  await expect(scope).toHaveValue("failed");
  expect(posts).toEqual([{ failed: true, request_id: uuid }]);
  await scope.selectOption("full");
  await button(page, "Review rerun").click();
  await button(page, "Confirm rerun").click();
  await expect(page.getByText(/Recorded attempt 4/)).toBeVisible();
  expect(posts).toEqual([{ failed: true, request_id: uuid }, { request_id: uuid }]);
  expect(posts[0]!.request_id).not.toBe(posts[1]!.request_id);
});

test("refresh closes a stale confirmation and loss of push access discards a pending request", async ({
  page,
}) => {
  let writer = true;
  let current: unknown = finished(a.run_cancelling);
  let release!: () => void;
  const gate = new Promise<void>((resolve) => (release = resolve));
  let writes = 0;
  await open(page, path, {
    [repo]: (r) => r.fulfill({ json: writer ? f.repo : reader }),
    [path]: (r) => r.fulfill({ json: current }),
    [path + "/cancel"]: async (r) => {
      writes++;
      await gate;
      await failure(r, 403, "forbidden");
    },
  });
  await button(page, "Review rerun").click();
  await expect(button(page, "Confirm rerun")).toBeVisible();
  current = a.run;
  await button(page, "Refresh run").click();
  await button(page, "Cancel run").click();
  await expect(button(page, "Confirm rerun")).toHaveCount(0);
  await button(page, "Confirm cancellation").evaluate((node) => {
    (node as HTMLButtonElement).click();
    (node as HTMLButtonElement).click();
  });
  await expect(page.getByText("Sending request…")).toBeVisible();
  await expect.poll(() => writes).toBe(1);
  writer = false;
  await button(page, "Refresh run").click();
  await expect(page.locator(".action-job")).toHaveCount(4);
  await expect(page.getByText("Sending request…")).toHaveCount(0);
  writer = true;
  await button(page, "Refresh run").click();
  await expect(button(page, "Cancel run")).toBeVisible();
  release();
  await page.waitForTimeout(150);
  await expect(button(page, "Cancel run")).toBeVisible();
  await expect(page.getByText(/Request ID/)).toHaveCount(0);
  expect(writes).toBe(1);
});

test("a permission check hides recovery and leaving clears it even on Back", async ({ page }) => {
  let pause = false;
  let release!: () => void;
  const gate = new Promise<void>((resolve) => (release = resolve));
  let writes = 0;
  await open(page, path, {
    [repo]: async (r) => {
      if (pause) await gate;
      await r.fulfill({ json: f.repo });
    },
    [repo + "/actions/runs"]: mock(a.runs),
    [path]: mock(a.run),
    [path + "/cancel"]: async (r) => {
      writes++;
      await r.abort();
    },
  });
  await button(page, "Cancel run").click();
  await button(page, "Confirm cancellation").click();
  const retry = button(page, "Retry original request");
  await expect(retry).toBeVisible();
  pause = true;
  await button(page, "Refresh run").click();
  await expect(page.getByText("Checking permissions")).toBeVisible();
  await expect(retry).toHaveCount(0);
  await expect(page.getByText(/Request ID/)).toHaveCount(0);
  release();
  await expect(retry).toBeVisible();
  await page.getByRole("link", { name: "Back to Actions runs" }).click();
  await button(page, "Leave page").click();
  await expect(page.getByRole("heading", { name: "Actions runs" })).toBeVisible();
  await page.goBack();
  await expect(button(page, "Cancel run")).toBeVisible();
  await expect(retry).toHaveCount(0);
  expect(writes).toBe(1);
});
