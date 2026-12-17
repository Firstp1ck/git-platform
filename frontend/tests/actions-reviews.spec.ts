import { expect, test, type Page, type Route } from "@playwright/test";
import a from "../../wiki/fixtures/actions.json" with { type: "json" };
import f from "../../wiki/fixtures/responses.json" with { type: "json" };
import { open, repo, fits, failure } from "./fixtures";

const path = repo + "/actions/runs/51";
const pending = path + "/pending_deployments";
const run = structuredClone(a.run);
run.latest_attempt.triggering_actor = "alex";
const gates = run.latest_attempt.jobs.slice(2).map((job, i) => {
  job.reason = "environment_pending";
  return {
    id: 5 + i,
    environment: "Production",
    job_name: job.name,
    job_id: job.job_id,
    matrix_key: job.matrix_key,
    wait_timer_ends_at: "2098-12-01T12:00:00Z",
    expires_at: "2099-01-01T12:00:00Z",
    current_user_can_approve: true,
  };
});
const list = { run_id: 51, attempt: 2, items: gates };
const reader = { ...f.repo, role: "reader", can_push: false, can_administer: false };
const mock = (json: unknown) => (r: Route) => r.fulfill({ json });
const button = (page: Page, name: string) => page.getByRole("button", { name, exact: true });
test("listed reader confirms the entire environment by keyboard", async ({ page }) => {
  const writes: unknown[] = [];
  await open(page, path, {
    [repo]: mock(reader),
    [path]: mock(run),
    [pending]: (r) => {
      if (r.request().method() === "GET") return mock(list)(r);
      writes.push(r.request().postDataJSON());
      return mock({ ...list, items: gates.map((g) => ({ ...g, status: "approved" })) })(r);
    },
  });
  await expect(page.getByText(/Your account is a reviewer/).first()).toBeVisible();
  await expect(button(page, "Approve Production")).toBeVisible();
  await expect(button(page, "Cancel run")).toHaveCount(0);
  await button(page, "Approve Production").press("Enter");
  await expect(button(page, "Cancel review")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(button(page, "Approve Production")).toBeFocused();
  expect(writes).toHaveLength(0);
  await page.keyboard.press("Enter");
  const panel = page.getByRole("region", { name: "Review Production" });
  for (const gate of gates) {
    await expect(panel).toContainText(gate.matrix_key);
    await expect(panel).toContainText("Gate " + gate.id);
  }
  await expect(panel).toContainText("Wait timer ends");
  await expect(panel).toContainText("Expires");
  const comment = page.getByLabel("Review comment");
  await comment.fill("x".repeat(1001));
  await expect(button(page, "Confirm approval")).toBeDisabled();
  await comment.fill("  ready 😀 ");
  await button(page, "Confirm approval").press("Enter");
  await expect(page.getByText(/Review receipt/)).toBeVisible();
  await expect(page.getByText(/Approved. The job/)).toHaveCount(2);
  expect(writes).toEqual([
    {
      environments: "Production",
      gates: "5,6",
      comment: "  ready 😀 ",
      state: "approved",
      request_id: expect.stringMatching(/^[a-f0-9-]{36}$/),
    },
  ]);
});

test("owner cannot select a partial environment or a stale list", async ({ page }) => {
  let reply = list;
  await open(page, path, { [path]: mock(run), [pending]: (r) => mock(reply)(r) });
  await button(page, "Reject Production").click();
  reply = { ...list, items: [gates[0]!, { ...gates[1]!, current_user_can_approve: false }] };
  await button(page, "Refresh run").click();
  await expect(page.getByText(/Your account is a reviewer/)).toHaveCount(1);
  await expect(button(page, "Confirm rejection")).toHaveCount(0);
  await expect(button(page, "Approve Production")).toHaveCount(0);
  reply = { ...list, attempt: 3 };
  await button(page, "Refresh run").click();
  await expect(page.getByText(/review list belongs to another attempt/).first()).toBeVisible();
  await expect(button(page, "Reject Production")).toHaveCount(0);
});

test("lost rejection replays only the original gates across pending failure and a newer attempt", async ({
  page,
}) => {
  const writes: string[] = [];
  let current = run,
    broken = false;
  await open(page, path, {
    [path]: (r) => mock(current)(r),
    [pending]: (r) => {
      if (r.request().method() === "GET")
        return broken ? failure(r, 503, "offline") : mock(list)(r);
      writes.push(r.request().postData()!);
      if (writes.length === 1) return r.abort();
      return mock({
        ...list,
        items: gates.map((g, i) => ({ ...g, status: i ? "cancelled" : "expired" })),
      })(r);
    },
  });
  await button(page, "Reject Production").click();
  await page.getByLabel("Review comment").fill(" keep this private ");
  await button(page, "Confirm rejection").evaluate((node) => {
    (node as HTMLButtonElement).click();
    (node as HTMLButtonElement).click();
  });
  const retry = button(page, "Retry original review");
  await expect(retry).toBeEnabled();
  await expect(button(page, "Cancel run")).toHaveCount(0);
  broken = true;
  await button(page, "Refresh run").click();
  await expect(page.getByText(/Could not load pending reviews/).first()).toBeVisible();
  await expect(retry).toBeEnabled();
  current = structuredClone(a.run);
  const next = { id: 63, attempt_number: 3, admission_id: 11 };
  Object.assign(current.latest_attempt, next);
  current.attempt_count++;
  current.attempts.unshift({ ...current.attempts[0]!, ...next });
  await button(page, "Refresh run").click();
  await expect(page.getByText("Attempt 3 of 3")).toBeVisible();
  expect(writes).toHaveLength(1);
  await retry.click();
  await expect(page.getByText(/Expired before/)).toBeVisible();
  await expect(page.getByText(/Job already ended/)).toBeVisible();
  await expect(page.getByText(/Attempt 2 · Requested rejection/)).toBeVisible();
  await expect(button(page, "Cancel run")).toBeVisible();
  expect(writes).toEqual([writes[0]!, writes[0]!]);
  expect(JSON.parse(writes[0]!)).toMatchObject({
    state: "rejected",
    comment: " keep this private ",
    gates: "5,6",
  });
  await expect(page.locator("body")).not.toContainText("keep this private");
});

test("a reader can retry the original review while the run is unavailable", async ({ page }) => {
  const writes: string[] = [];
  await open(page, path, {
    [repo]: mock(reader),
    [path]: (r) => (writes.length === 1 ? failure(r, 503, "offline") : mock(run)(r)),
    [pending]: (r) => {
      if (r.request().method() === "GET") return mock(list)(r);
      writes.push(r.request().postData()!);
      if (writes.length === 1) return r.abort();
      return mock({
        ...list,
        items: gates.map((g) => ({ ...g, status: "approved" })),
      })(r);
    },
  });
  await button(page, "Approve Production").click();
  await page.getByLabel("Review comment").fill("Original review");
  await button(page, "Confirm approval").click();
  const retry = button(page, "Retry original review");
  await expect(retry).toBeEnabled();
  await button(page, "Refresh run").click();
  await expect(page.getByText("Could not load the run.")).toBeVisible();
  await expect(button(page, "Approve Production")).toHaveCount(0);
  expect(writes).toHaveLength(1);
  await expect(retry).toBeEnabled({ timeout: 1500 });
  await retry.click();
  await expect(page.getByText(/Review receipt/)).toBeVisible();
  expect(writes).toEqual([writes[0]!, writes[0]!]);
});

test("a pending cancellation excludes reviews until resolved", async ({ page }) => {
  let release!: () => void;
  const hold = new Promise<void>((resolve) => (release = resolve));
  await open(page, path, {
    [path]: mock(run),
    [pending]: mock(list),
    [path + "/cancel"]: async (r) => {
      await hold;
      await failure(r, 409, "actions_run_finished");
    },
  });
  await button(page, "Approve Production").click();
  await button(page, "Cancel run").click();
  await button(page, "Confirm cancellation").click();
  try {
    await expect(page.getByText("Sending request…")).toBeVisible();
    await expect(button(page, "Confirm approval")).toHaveCount(0);
  } finally {
    release();
  }
  await expect(button(page, "Approve Production")).toBeVisible();
});

test("changed gates require a new confirmation and forbidden replies remove recovery", async ({
  page,
}) => {
  let writes = 0;
  await open(page, path, {
    [path]: mock(run),
    [pending]: (r) => {
      if (r.request().method() === "GET")
        return mock({ ...list, items: gates.map((g) => ({ ...g, id: g.id + writes * 10 })) })(r);
      writes++;
      if (writes === 1) return failure(r, 409, "actions_deployments_changed");
      if (writes === 2) return mock({ ...list, attempt: 99 })(r);
      return failure(r, 403, "forbidden");
    },
  });
  await button(page, "Approve Production").click();
  await button(page, "Confirm approval").click();
  await expect(page.getByText(/Pending jobs changed/)).toBeVisible();
  await expect(page.getByText(/Gate 15/)).toBeVisible();
  await expect(button(page, "Confirm approval")).toHaveCount(0);
  await button(page, "Approve Production").click();
  await button(page, "Confirm approval").click();
  await button(page, "Retry original review").click();
  await expect(page.getByText(/Request ID/)).toHaveCount(0);
  await expect(button(page, "Retry original review")).toHaveCount(0);
  expect(writes).toBe(3);
});

test("long environment names and matrix keys wrap at 320px in both themes", async ({ page }) => {
  const environment = "a".repeat(255);
  const long = structuredClone(run);
  const items = gates.map((gate, i) => {
    const matrix_key = String(i) + "x".repeat(127);
    long.latest_attempt.jobs[i + 2]!.matrix_key = matrix_key;
    return { ...gate, environment, matrix_key };
  });
  await page.setViewportSize({ width: 320, height: 760 });
  await open(page, path, {
    [repo]: mock(reader),
    [path]: mock(long),
    [pending]: mock({ ...list, items }),
  });
  await button(page, "Reject " + environment).click();
  for (const colorScheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme });
    await expect(button(page, "Confirm rejection")).toBeVisible();
    await fits(page);
  }
});

test("a decision covers only the chosen environment and refreshes current jobs independently", async ({
  page,
}) => {
  const selected = { ...gates[1]!, environment: "Staging" };
  const writes: unknown[] = [];
  await open(page, path, {
    [path]: (r) => (writes.length ? failure(r, 503, "offline") : mock(run)(r)),
    [pending]: (r) => {
      if (r.request().method() === "GET") return mock({ ...list, items: [gates[0], selected] })(r);
      writes.push(r.request().postDataJSON());
      return mock({ ...list, items: [{ ...selected, status: "invalidated" }] })(r);
    },
  });
  await button(page, "Reject Staging").click();
  await button(page, "Confirm rejection").click();
  await expect(page.getByText(/Could not load the run/)).toBeVisible();
  await expect(page.getByText(/Invalidated because/)).toBeVisible();
  expect(writes).toEqual([
    {
      environments: "Staging",
      gates: "6",
      state: "rejected",
      comment: "",
      request_id: expect.any(String),
    },
  ]);
});

test("membership loss discards the pending decision and ignores its late reply", async ({
  page,
}) => {
  let member = true;
  let release!: () => void;
  const hold = new Promise<void>((resolve) => (release = resolve));
  const visitor = { ...reader, role: "visitor", can_collaborate: false, visibility: "public" };
  await open(page, path, {
    [repo]: (r) => mock(member ? reader : visitor)(r),
    [path]: mock(run),
    [pending]: async (r) => {
      if (r.request().method() === "GET") return mock(list)(r);
      await hold;
      await mock({ ...list, items: gates.map((g) => ({ ...g, status: "approved" })) })(r);
    },
  });
  await button(page, "Approve Production").click();
  await button(page, "Confirm approval").click();
  try {
    await expect(page.getByText("Sending review…")).toBeVisible();
    member = false;
    await button(page, "Refresh run").click();
    await expect(page.getByText(/Only repository members can view Actions runs/)).toBeVisible();
    await expect(page.getByText(/Request ID/)).toHaveCount(0);
  } finally {
    release();
  }
  member = true;
  await page.getByRole("button", { name: "Refresh access" }).click();
  await expect(button(page, "Approve Production")).toBeVisible();
  await expect(page.getByText(/Review receipt|Request ID/)).toHaveCount(0);
});
