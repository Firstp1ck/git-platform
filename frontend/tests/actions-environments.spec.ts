import { expect, test, type Page, type Route } from "@playwright/test";
import f from "../../wiki/fixtures/responses.json" with { type: "json" };
import { failure, fits, open, repo } from "./fixtures";

const actions = repo + "/actions";
const path = actions + "/environments";
const row = {
  name: "Production",
  version: 7,
  reviewers: ["", "lab"],
  wait_timer: 17,
  branch_policy: "selected",
  patterns: ["branch:release/*", "tag:v*"],
  receiver: "builds",
  updated_by: "alex",
  updated_at: "2026-06-01T10:20:00Z",
};
const target = path + "/" + row.name;
const reader = { ...f.repo, role: "reader", can_administer: false, can_push: false };
const mock = (json: unknown) => (r: Route) => r.fulfill({ json });
const routes = { [path]: mock({ items: [row] }), [target]: mock(row) };
const button = (page: Page, name: string) => page.getByRole("button", { name, exact: true });

test("members open Environments from Actions and inspect by name", async ({ page }) => {
  await open(page, actions, {
    ...routes,
    [repo]: mock(reader),
    [actions]: mock({ items: [], next: null }),
  });
  await expect(page.getByRole("heading", { name: "Actions", exact: true })).toBeVisible();
  const link = page.getByRole("link", { name: "Environments", exact: true });
  await expect(link).toHaveAttribute("href", path);
  await link.press("Enter");
  await page.getByLabel("Environment name").fill("pRODuction");
  await button(page, "Inspect environment").press("Enter");
  await expect(page.getByText("Production · version 7", { exact: true })).toBeVisible();
  for (const text of [
    "Missing reviewer",
    "lab",
    "17 minutes",
    "branch:release/*",
    "tag:v*",
    "builds",
    "alex",
    "2026-06-01",
  ])
    await expect(page.locator(".environment-detail")).toContainText(text);
  await expect(
    page.getByRole("button", { name: /Create environment|Edit rules|Delete environment/ }),
  ).toHaveCount(0);
});

const inspect = (page: Page) => button(page, "Inspect Production").click();
const refresh = (page: Page) => button(page, "Refresh environments").click();
const retry = (page: Page) => button(page, "Retry original request");

test("visitors and signed-out users never read rules", async ({ page }) => {
  let guest = false,
    reads = 0;
  await open(page, path, {
    [repo]: mock({ ...reader, role: "visitor", visibility: "public", can_collaborate: false }),
    "/session": (r) => mock(guest ? f.logout : f.session)(r),
    [path]: (r) => {
      reads++;
      return routes[path]!(r);
    },
  });
  await expect(page.getByText(/Only repository members can view environments/)).toBeVisible();
  guest = true;
  await page.goto(path);
  await expect(page.getByRole("alert").getByRole("link", { name: "Sign in" })).toHaveAttribute(
    "href",
    "/login?next=" + encodeURIComponent(path),
  );
  expect(reads).toBe(0);
});

test("legacy, invalid and empty lists cannot be confused", async ({ page }) => {
  let mode = 0;
  await open(page, path, {
    [path]: (r) =>
      mode === 0
        ? failure(r, 404, "not_found")
        : mock({ items: mode === 1 ? [{ ...row, value: "hidden" }] : [] })(r),
  });
  await expect(page.getByText(/does not support Actions environments/)).toBeVisible();
  mode++;
  await refresh(page);
  await expect(page.getByText(/Could not verify the environment list/)).toBeVisible();
  await expect(button(page, "Create environment")).toHaveCount(0);
  await expect(page.locator("main")).not.toContainText("Production");
  mode++;
  await refresh(page);
  await expect(page.getByText("No environments configured.")).toBeVisible();
  await expect(button(page, "Create environment")).toBeEnabled();
});

test("a stale detail cannot open an editor", async ({ page }) => {
  await open(page, path, { ...routes, [target]: mock({ ...row, version: 8 }) });
  await inspect(page);
  await expect(page.getByText(/Could not verify these rules/)).toBeVisible();
  await expect(button(page, "Edit rules")).toHaveCount(0);
});

test("keyboard review and cancellation at 320px in both themes, then create once", async ({
  page,
}) => {
  const posts: string[] = [];
  const name = "A".repeat(255);
  await open(page, path, {
    ...routes,
    [path + "/" + name]: (r) => {
      posts.push(r.request().postData()!);
      return mock({ name, version: 29 })(r);
    },
  });
  await button(page, "Create environment").click();
  const input = page.getByLabel("New environment name");
  await input.fill("production");
  await expect(button(page, "Review change")).toBeDisabled();
  await input.fill(name);
  await page.getByLabel("Reviewers", { exact: true }).fill("lab,alex");
  await page.getByLabel("Wait timer (minutes)").fill("30");
  await page.getByLabel("Deployment policy").selectOption("selected");
  const patterns = "branch:" + "x".repeat(255) + "\ntag:v*";
  await page.getByLabel("Branch and tag patterns").fill(patterns);
  await page.getByLabel("Deployment receiver").selectOption("choose");
  await page.getByLabel("Destination name").fill("builds");
  await page.setViewportSize({ width: 320, height: 740 });
  for (const colorScheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme });
    await fits(page);
    await button(page, "Review change").press("Enter");
    await expect(button(page, "Cancel")).toBeFocused();
    await expect(page.locator(".approval-confirm")).toContainText("version 0");
    await expect(page.locator(".approval-confirm")).toContainText("current settings for builds");
    await fits(page);
    await page.keyboard.press("Escape");
    await expect(input).toHaveValue(name);
  }
  expect(posts).toHaveLength(0);
  await button(page, "Review change").click();
  await button(page, "Confirm save").press("Enter");
  await expect(page.getByText(/recorded a change.*version 29/)).toBeVisible();
  expect(posts).toHaveLength(1);
  expect(JSON.parse(posts[0]!)).toEqual({
    version: "0",
    reviewers: "lab,alex",
    wait_timer: "30",
    branch_policy: "selected",
    patterns,
    receiver: "builds",
    request_id: expect.stringMatching(/^[a-f0-9-]{36}$/),
  });
});

for (const binding of ["keep", "choose", "clear"] as const) {
  test("replace all protections and " + binding + " the receiver", async ({ page }) => {
    const posts: string[] = [];
    await open(page, path, {
      ...routes,
      [target]: (r) => {
        if (r.request().method() === "GET") return mock(row)(r);
        posts.push(r.request().postData()!);
        return mock({ name: row.name, version: 39 })(r);
      },
    });
    await inspect(page);
    await button(page, "Edit rules").click();
    await expect(button(page, "Review change")).toBeDisabled();
    await page.getByLabel("Reviewers", { exact: true }).fill("");
    await page.getByLabel("Wait timer (minutes)").fill("0");
    await page.getByLabel("Deployment policy").selectOption("all");
    if (binding !== "keep") await page.getByLabel("Deployment receiver").selectOption(binding);
    await button(page, "Review change").click();
    const panel = page.locator(".approval-confirm");
    for (const text of [
      "Removes required approval",
      "Removes the wait timer",
      "Removes branch and tag restrictions",
      "invalidates jobs",
      binding === "keep"
        ? "saved revision of builds"
        : binding === "choose"
          ? "current settings for builds"
          : "Remove the receiver",
    ])
      await expect(panel).toContainText(text);
    expect(posts).toHaveLength(0);
    await button(page, "Confirm save").click();
    await expect(page.getByText(/recorded a change.*version 39/)).toBeVisible();
    expect(JSON.parse(posts[0]!)).toEqual({
      version: "7",
      reviewers: "",
      wait_timer: "0",
      branch_policy: "all",
      patterns: "",
      request_id: expect.any(String),
      ...(binding === "keep" ? {} : { receiver: binding === "clear" ? "" : "builds" }),
    });
  });
}

test("conflict refresh preserves the original draft version and blocks resubmission", async ({
  page,
}) => {
  let posts = 0;
  await open(page, path, {
    [path]: (r) => mock({ items: [posts ? { ...row, version: 21 } : row] })(r),
    [target]: (r) => {
      if (r.request().method() === "GET") return mock(row)(r);
      posts++;
      return failure(r, 409, "actions_environment_conflict");
    },
  });
  await inspect(page);
  await button(page, "Edit rules").click();
  await page.getByLabel("Reviewers", { exact: true }).fill("alex");
  await button(page, "Review change").click();
  await button(page, "Confirm save").click();
  await expect(page.getByText(/draft at version 7/)).toBeVisible();
  await expect(page.getByText(/out of date/)).toBeVisible();
  await expect(page.getByLabel("Reviewers", { exact: true })).toHaveValue("alex");
  await expect(button(page, "Review change")).toBeDisabled();
  expect(posts).toBe(1);
});

test("lost deletion replays identical bytes across failed reads, malformed receipts and recreation", async ({
  page,
}) => {
  const posts: string[] = [];
  let down = false;
  await open(page, path, {
    ...routes,
    [path]: (r) =>
      down
        ? failure(r, 500, "unavailable")
        : mock({ items: [posts.length ? { ...row, name: "PRODUCTION", version: 54 } : row] })(r),
    [target + "/delete"]: (r) => {
      posts.push(r.request().postData()!);
      switch (posts.length) {
        case 1:
          return r.abort();
        case 2:
          return mock({ name: "PRODUCTION", deleted: true })(r);
        case 3:
          return failure(r, 429, "rate_limit");
        case 4:
          return failure(r, 503, "recovery_required");
        default:
          return mock({ name: row.name, deleted: true })(r);
      }
    },
  });
  await inspect(page);
  const remove = button(page, "Delete environment");
  await remove.press("Enter");
  await expect(page.locator(".approval-confirm")).toContainText(
    "Deleting Production also deletes all its variables and secrets",
  );
  await expect(button(page, "Cancel")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(remove).toBeFocused();
  expect(posts).toHaveLength(0);
  await remove.click();
  await button(page, "Confirm deletion").evaluate((el) => {
    (el as HTMLButtonElement).click();
    (el as HTMLButtonElement).click();
  });
  await expect(retry(page)).toBeVisible();
  expect(posts).toHaveLength(1);
  down = true;
  await refresh(page);
  await expect(page.getByText(/Could not verify the environment list/)).toBeVisible();
  await retry(page).click();
  await expect(retry(page)).toBeVisible();
  down = false;
  await refresh(page);
  await expect(page.getByText(/Version 54/)).toBeVisible();
  await expect(button(page, "Create environment")).toBeDisabled();
  for (let i = 3; i <= 5; i++) {
    await retry(page).click();
    await expect.poll(() => posts.length).toBe(i);
  }
  await expect(page.getByText(/recorded deletion of Production/)).toBeVisible();
  await expect(page.getByText(/Version 54/)).toBeVisible();
  expect(new Set(posts).size).toBe(1);
  expect(JSON.parse(posts[0]!)).toEqual({ version: "7", request_id: expect.any(String) });
});

test("permission checks hide uncertain saves and demotion permanently drops recovery", async ({
  page,
}) => {
  let admin = true,
    hold = false;
  let release!: () => void;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  const posts: string[] = [];
  await open(page, path, {
    ...routes,
    [repo]: async (r) => {
      if (hold) await gate;
      await mock(admin ? f.repo : reader)(r);
    },
    [target]: (r) => {
      if (r.request().method() === "GET") return mock(row)(r);
      posts.push(r.request().postData()!);
      return posts.length === 1 ? r.abort() : failure(r, 403, "csrf_failed");
    },
  });
  await inspect(page);
  await button(page, "Edit rules").click();
  await page.getByLabel("Reviewers", { exact: true }).fill("alex");
  await button(page, "Review change").click();
  await button(page, "Confirm save").click();
  await retry(page).click();
  await expect(retry(page)).toBeVisible();
  expect(posts).toHaveLength(2);
  expect(posts[0]).toBe(posts[1]);
  hold = true;
  await refresh(page);
  await expect(page.getByText("Access unconfirmed")).toBeVisible();
  await expect(page.locator("main")).not.toContainText("Production");
  await expect(retry(page)).toHaveCount(0);
  release();
  await expect(retry(page)).toBeVisible();
  admin = false;
  await refresh(page);
  await expect(button(page, "Inspect Production")).toBeEnabled();
  await expect(retry(page)).toHaveCount(0);
  admin = true;
  await refresh(page);
  await expect(button(page, "Create environment")).toBeEnabled();
  await expect(retry(page)).toHaveCount(0);
  expect(posts).toHaveLength(2);
});

test("another administrator never inherits the draft or private detail", async ({ page }) => {
  let switched = false;
  await open(page, path, {
    ...routes,
    "/session": (r) => mock(switched ? { ...f.session, user: "alex" } : f.session)(r),
    [path]: (r) => mock({ items: switched ? [] : [row] })(r),
  });
  await inspect(page);
  await button(page, "Edit rules").click();
  await page.getByLabel("Reviewers", { exact: true }).fill("private");
  switched = true;
  await page.evaluate(() => {
    const channel = new BroadcastChannel("git-platform-session");
    channel.postMessage("changed");
    channel.close();
  });
  await expect(page.getByText("No environments configured.")).toBeVisible();
  await expect(page.getByLabel("Reviewers", { exact: true })).toHaveCount(0);
  await expect(page.locator("main")).not.toContainText("Production");
  await expect(button(page, "Create environment")).toBeEnabled();
});

test("a late detail response cannot replace the next selection", async ({ page }) => {
  const next = { ...row, name: "staging", version: 22 };
  let release!: () => void;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  let reads = 0;
  await open(page, path, {
    [path]: mock({ items: [row, next] }),
    [target]: async (r) => {
      reads++;
      await gate;
      await mock(row)(r);
    },
    [path + "/staging"]: mock(next),
  });
  await inspect(page);
  await expect.poll(() => reads).toBe(1);
  await button(page, "Inspect staging").click();
  await expect(page.locator(".environment-detail")).toContainText("staging · version 22");
  release();
  await button(page, "Edit rules").click();
  await expect(page.getByText("Edit staging · draft at version 22")).toBeVisible();
});

test("a replayed save confirms the original revision separately from newer rules", async ({
  page,
}) => {
  const posts: string[] = [];
  await open(page, path, {
    [path]: (r) => mock({ items: [posts.length ? { ...row, version: 35 } : row] })(r),
    [target]: (r) => {
      if (r.request().method() === "GET") return mock(row)(r);
      posts.push(r.request().postData()!);
      return mock({ name: row.name, version: posts.length === 1 ? 7 : 18 })(r);
    },
  });
  await inspect(page);
  await button(page, "Edit rules").click();
  await page.getByLabel("Reviewers", { exact: true }).fill("alex");
  await button(page, "Review change").click();
  await button(page, "Confirm save").click();
  await expect(retry(page)).toBeVisible();
  await refresh(page);
  await expect(page.getByText(/Version 35/)).toBeVisible();
  await expect(page.locator(".approval-status")).toContainText("version 7");
  await retry(page).click();
  await expect(page.getByText(/recorded a change to Production at version 18/)).toBeVisible();
  await expect(page.getByText(/Version 35/)).toBeVisible();
  expect(posts).toHaveLength(2);
  expect(posts[0]).toBe(posts[1]);
  expect(JSON.parse(posts[0]!)).toEqual({
    request_id: expect.any(String),
    version: "7",
    wait_timer: "17",
    branch_policy: "selected",
    patterns: "branch:release/*\ntag:v*",
    reviewers: "alex",
  });
});
