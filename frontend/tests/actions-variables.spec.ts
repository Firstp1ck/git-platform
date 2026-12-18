import { expect, test, type Page, type Route } from "@playwright/test";
import f from "../../wiki/fixtures/responses.json" with { type: "json" };
import { failure, fits, open, repo } from "./fixtures";

const actions = repo + "/actions";
const path = actions + "/variables";
const target = path + "/TARGET";
const env = actions + "/environments/production/variables";
const metadata = { name: "TARGET", size: 2, updated_at: "2026-01-01T00:00:00Z", updated_by: "lab" };
const row = { ...metadata, version: 5 };
const reader = { ...f.repo, role: "reader", can_administer: false, can_push: false };
const mock = (json: unknown) => (r: Route) => r.fulfill({ json });
const routes = {
  [actions]: mock({ items: [], next: null }),
  [path]: mock({ items: [row] }),
  [target]: mock({ ...row, value: "eu" }),
};
const button = (page: Page, name: string) => page.getByRole("button", { name, exact: true });
const refresh = (page: Page) => button(page, "Refresh variables").click();
const retry = (page: Page) => button(page, "Retry original request");

test("members open Variables from Actions and read only the selected value", async ({ page }) => {
  const reads: string[] = [];
  await open(page, actions, {
    ...routes,
    [repo]: mock(reader),
    [path]: (r) => {
      reads.push(path);
      return routes[path]!(r);
    },
    [target]: (r) => {
      reads.push(target);
      return routes[target]!(r);
    },
  });
  await expect(page.getByRole("heading", { name: "Actions", exact: true })).toBeVisible();
  const link = page.getByRole("link", { name: "Variables", exact: true });
  await expect(link).toHaveAttribute("href", path);
  expect(reads).toEqual([]);
  await link.press("Enter");
  await expect(page.getByText(/2 bytes.*lab.*version 5/)).toBeVisible();
  expect(reads).toEqual([path]);
  await button(page, "Show TARGET").press("Enter");
  await expect(page.getByText('"eu"', { exact: true })).toBeVisible();
  expect(reads).toEqual([path, target]);
  await expect(page.getByRole("button", { name: /Create variable|Replace|Delete/ })).toHaveCount(0);
});

test("visitors and guests never load variables and sign-in returns to the member page", async ({
  page,
}) => {
  let guest = false;
  let reads = 0;
  await open(page, path, {
    [repo]: mock({ ...reader, role: "visitor", visibility: "public", can_collaborate: false }),
    "/session": (r) => mock(guest ? f.logout : f.session)(r),
    [path]: (r) => {
      reads++;
      return routes[path]!(r);
    },
  });
  await expect(page.getByText(/Only repository members can view variables/)).toBeVisible();
  guest = true;
  await page.goto(path);
  await expect(page.getByRole("alert").getByRole("link", { name: "Sign in" })).toHaveAttribute(
    "href",
    "/login?next=" + encodeURIComponent(path),
  );
  expect(reads).toBe(0);
});

async function create(page: Page, name = "region", value = "north") {
  await button(page, "Create variable").press("Enter");
  await page.getByLabel("Variable name", { exact: true }).fill(name);
  await page.getByRole("textbox", { name: "Value", exact: true }).fill(value);
}

test("review validates duplicates and preserves literal text and bytes at 320px", async ({
  page,
}) => {
  const posts: string[] = [];
  const value = "  <img src=x>\nβ\u202e" + "z".repeat(512) + "\n";
  const name = "B".repeat(128);
  await open(page, path, {
    ...routes,
    [path + "/" + name]: (r) => {
      posts.push(r.request().postData()!);
      return mock({ name, version: 19 })(r);
    },
  });
  await create(page, "target", value);
  await expect(page.getByText(/already exists/)).toBeVisible();
  await expect(button(page, "Review change")).toBeDisabled();
  await page.getByLabel("Variable name", { exact: true }).fill(name.toLowerCase());
  await page.setViewportSize({ width: 320, height: 740 });
  for (const colorScheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme });
    await fits(page);
    await button(page, "Review change").press("Enter");
    await expect(button(page, "Cancel")).toBeFocused();
    await expect(page.locator(".variable-value")).toContainText("\\u202e");
    await expect(page.locator(".variable-value img")).toHaveCount(0);
    await expect(page.getByText(/Repository · version 0 · 532 bytes/)).toBeVisible();
    await fits(page);
    await page.keyboard.press("Escape");
  }
  expect(posts).toHaveLength(0);
  await button(page, "Review change").click();
  await button(page, "Confirm save").click();
  await expect(page.getByText(/recorded a change.*version 19/)).toBeVisible();
  expect(JSON.parse(posts[0]!)).toEqual({
    version: "0",
    request_id: expect.stringMatching(/^[a-f0-9-]{36}$/),
    value,
  });
  await expect(page.locator("main")).not.toContainText("<img");
  expect(page.url()).not.toContain("img");
  expect(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]))).not.toContain(
    "<img",
  );
});

test("stored CRLF survives editing and a refused stale draft never adopts a later version", async ({
  page,
}) => {
  const stored = "a\r\nb\r";
  let version = 5;
  const posts: string[] = [];
  await open(page, path, {
    [path]: (r) => mock({ items: [{ ...row, size: 5, version }] })(r),
    [target]: (r) => {
      if (r.request().method() === "GET") return mock({ ...row, size: 5, value: stored })(r);
      posts.push(r.request().postData()!);
      version = 21;
      return r.fulfill({
        status: 409,
        json: { code: "actions_variable_conflict", detail: "echoed-private-value" },
      });
    },
  });
  await button(page, "Show TARGET").click();
  await button(page, "Replace value").click();
  const editor = page.getByLabel("Value as JSON string");
  await expect(editor).toHaveValue(JSON.stringify(stored));
  await editor.fill(JSON.stringify(stored + "!"));
  await refresh(page);
  await expect(editor).toHaveValue(JSON.stringify(stored + "!"));
  await button(page, "Review change").click();
  await button(page, "Confirm save").click();
  await expect(page.getByText(/draft is out of date/)).toBeVisible();
  await expect(editor).toHaveValue(JSON.stringify(stored + "!"));
  await expect(button(page, "Review change")).toBeDisabled();
  await expect(page.locator("main")).not.toContainText("echoed-private-value");
  await expect(page.getByText(/5 bytes.*lab.*version 21/)).toBeVisible();
  expect(JSON.parse(posts[0]!)).toEqual({
    version: "5",
    request_id: expect.any(String),
    value: stored + "!",
  });
});

test("environment uses its own revision and deletion requires a second deliberate action", async ({
  page,
}) => {
  const posts: string[] = [];
  const scope = { environment: "Production", version: 17 };
  await open(page, path, {
    ...routes,
    [env]: mock({ ...scope, items: [metadata] }),
    [env + "/TARGET"]: mock({ ...scope, ...metadata, value: "us" }),
    [env + "/TARGET/delete"]: (r) => {
      posts.push(r.request().postData()!);
      return mock({ ...scope, name: "TARGET", deleted: true, version: 28 })(r);
    },
  });
  const input = page.getByLabel("Environment name");
  await input.fill("...");
  await expect(button(page, "Open environment")).toBeDisabled();
  await input.fill("production");
  await button(page, "Open environment").click();
  await expect(page.getByText(/Environment Production variables/)).toBeVisible();
  await button(page, "Show TARGET").click();
  await expect(page.getByText('"us"', { exact: true })).toBeVisible();
  await button(page, "Delete TARGET").press("Enter");
  await expect(page.getByText(/invalidates jobs/)).toBeVisible();
  await expect(page.getByText(/Environment Production · version 17 · 2 bytes/)).toBeVisible();
  await page.keyboard.press("Enter");
  await expect(button(page, "Delete TARGET")).toBeFocused();
  expect(posts).toHaveLength(0);
  await button(page, "Delete TARGET").click();
  await button(page, "Confirm deletion").click();
  await expect(page.getByText(/recorded deletion of TARGET at version 28/)).toBeVisible();
  expect(JSON.parse(posts[0]!)).toEqual({ version: "17", request_id: expect.any(String) });
});

test("lost replies lock scope and replay identical bytes after later changes and blocked retries", async ({
  page,
}) => {
  const posts: string[] = [];
  await open(page, path, {
    ...routes,
    [path]: (r) =>
      mock({ items: posts.length ? [{ ...row, name: "REGION", version: 32 }] : [] })(r),
    [path + "/REGION"]: (r) => {
      posts.push(r.request().postData()!);
      switch (posts.length) {
        case 1:
          return r.abort();
        case 2:
          return mock({ name: "OTHER", version: 23 })(r);
        case 3:
          return failure(r, 403, "csrf_failed");
        case 4:
          return failure(r, 429, "rate_limit");
        case 5:
          return failure(r, 503, "recovery_required");
        default:
          return mock({ name: "REGION", version: 23 })(r);
      }
    },
  });
  await create(page);
  await button(page, "Review change").click();
  await button(page, "Confirm save").click();
  await expect(retry(page)).toBeVisible();
  await page.getByRole("link", { name: "Back to Actions" }).click();
  await button(page, "Stay").click();
  await refresh(page);
  await expect(page.getByText(/lab.*version 32/)).toBeVisible();
  await expect(page.getByLabel("Environment name")).toBeDisabled();
  await expect(button(page, "Create variable")).toBeDisabled();
  expect(posts).toHaveLength(1);
  for (let i = 2; i <= 6; i++) {
    await retry(page).click();
    await expect.poll(() => posts.length).toBe(i);
  }
  await expect(page.getByText(/recorded a change to REGION at version 23/)).toBeVisible();
  await expect(page.getByText(/lab.*version 32/)).toBeVisible();
  expect(new Set(posts).size).toBe(1);
});

function gate() {
  let release!: () => void;
  const waiting = new Promise<void>((resolve) => {
    release = resolve;
  });
  return { waiting, release };
}

test("checking permissions hides an unresolved request and a downgrade discards it", async ({
  page,
}) => {
  let admin = true,
    hold = false;
  const gateRead = gate();
  await open(page, path, {
    ...routes,
    [repo]: async (r) => {
      if (hold) await gateRead.waiting;
      await mock(admin ? f.repo : reader)(r);
    },
    [target + "/delete"]: (r) => r.abort(),
  });
  await button(page, "Delete TARGET").click();
  await button(page, "Confirm deletion").click();
  await expect(retry(page)).toBeVisible();
  hold = true;
  await refresh(page);
  await expect(page.getByText("Access unconfirmed")).toBeVisible();
  await expect(page.locator("main")).not.toContainText("TARGET");
  await expect(retry(page)).toHaveCount(0);
  gateRead.release();
  await expect(retry(page)).toBeVisible();
  admin = false;
  await refresh(page);
  await expect(button(page, "Show TARGET")).toBeVisible();
  await expect(retry(page)).toHaveCount(0);
  admin = true;
  await refresh(page);
  await expect(button(page, "Delete TARGET")).toBeVisible();
  await expect(retry(page)).toHaveCount(0);
});

test("leaving during a pending change disposes recovery and ignores a late receipt", async ({
  page,
}) => {
  const post = gate();
  let writes = 0;
  await open(page, path, {
    ...routes,
    [target + "/delete"]: async (r) => {
      writes++;
      await post.waiting;
      await mock({ name: "TARGET", deleted: true })(r);
    },
  });
  await button(page, "Delete TARGET").click();
  await button(page, "Confirm deletion").click();
  await expect.poll(() => writes).toBe(1);
  await expect(button(page, "Create variable")).toBeDisabled();
  await expect(page.getByLabel("Environment name")).toBeDisabled();
  await page.getByRole("link", { name: "Back to Actions" }).click();
  await button(page, "Leave page").click();
  await page.getByRole("link", { name: "Variables", exact: true }).click();
  await expect(button(page, "Delete TARGET")).toBeEnabled();
  post.release();
  await button(page, "Show TARGET").click();
  await expect(page.getByText('"eu"', { exact: true })).toBeVisible();
  await expect(page.locator("main")).not.toContainText("recorded deletion");
  await expect(retry(page)).toHaveCount(0);
  expect(writes).toBe(1);
});

test("a changed selection ignores delayed replies and malformed data never reveals a value", async ({
  page,
}) => {
  const first = gate();
  let reads = 0,
    malformed = false;
  await open(page, path, {
    [path]: (r) =>
      mock({ items: malformed ? [{ ...row, value: "never" }] : [{ ...row, name: "FIRST" }, row] })(
        r,
      ),
    [path + "/FIRST"]: async (r) => {
      reads++;
      await first.waiting;
      await mock({ ...row, name: "FIRST", value: "aa" })(r);
    },
    [target]: mock({ ...row, value: "should not leak" }),
  });
  await button(page, "Show FIRST").click();
  await expect.poll(() => reads).toBe(1);
  await button(page, "Show TARGET").click();
  await expect(page.getByText(/Could not verify this value/)).toBeVisible();
  first.release();
  await expect(page.locator("main")).not.toContainText("should not leak");
  await expect(page.locator(".variable-value")).toHaveCount(0);
  malformed = true;
  await refresh(page);
  await expect(page.getByText(/Could not load variables/)).toBeVisible();
  await expect(button(page, "Create variable")).toHaveCount(0);
  await expect(page.locator("main")).not.toContainText("never");
});

test("environment creation reviews a positive revision and keeps recovery after a mismatched scope", async ({
  page,
}) => {
  const posts: string[] = [];
  await open(page, path, {
    ...routes,
    [env]: mock({ environment: "Production", version: 11, items: [] }),
    [env + "/REGION"]: (r) => {
      posts.push(r.request().postData()!);
      return mock({
        name: "REGION",
        version: 28,
        environment: posts.length === 1 ? "stage" : "Production",
      })(r);
    },
  });
  await page.getByLabel("Environment name").fill("production");
  await button(page, "Open environment").click();
  await expect(page.getByText(/No variables in this scope/)).toBeVisible();
  await create(page);
  await button(page, "Review change").click();
  await expect(page.getByText(/Environment Production · version 11 · 5 bytes/)).toBeVisible();
  await button(page, "Confirm save").click();
  await retry(page).click();
  await expect(page.getByText(/recorded a change to REGION at version 28/)).toBeVisible();
  expect(posts).toHaveLength(2);
  expect(posts[0]).toBe(posts[1]);
  expect(JSON.parse(posts[0]!)).toEqual({
    version: "11",
    request_id: expect.any(String),
    value: "north",
  });
});

test("account changes clear the draft and selected value even for another administrator", async ({
  page,
}) => {
  let switched = false;
  await open(page, path, {
    ...routes,
    "/session": (r) => mock(switched ? { ...f.session, user: "alex" } : f.session)(r),
    [path]: (r) => mock({ items: switched ? [] : [row] })(r),
  });
  await button(page, "Show TARGET").click();
  await button(page, "Replace value").click();
  await page.getByRole("textbox", { name: "Value", exact: true }).fill("private-draft");
  switched = true;
  await page.evaluate(() => {
    const channel = new BroadcastChannel("git-platform-session");
    channel.postMessage("changed");
    channel.close();
  });
  await expect(page.getByText(/No variables in this scope/)).toBeVisible();
  await expect(page.locator(".variable-value")).toHaveCount(0);
  await expect(page.getByRole("textbox", { name: "Value", exact: true })).toHaveCount(0);
  await expect(button(page, "Create variable")).toBeEnabled();
});

test("a denied detail read removes private data and discards the edit", async ({ page }) => {
  await open(page, path, { ...routes, [target]: (r) => failure(r, 403, "forbidden") });
  await create(page);
  await button(page, "Show TARGET").click();
  await expect(page.getByText(/Only repository members can view variables/)).toBeVisible();
  await expect(page.locator("main")).not.toContainText("TARGET");
  await expect(page.getByRole("textbox", { name: "Value", exact: true })).toHaveCount(0);
});

test("long environment and variable names reflow during review and recovery", async ({ page }) => {
  const environment = "A".repeat(255);
  const name = "B".repeat(128);
  const scope = actions + "/environments/" + environment + "/variables";
  const posts: string[] = [];
  await page.setViewportSize({ width: 320, height: 740 });
  await open(page, path, {
    ...routes,
    [scope]: mock({ environment, version: 12, items: [{ ...metadata, name }] }),
    [scope + "/NEW"]: (r) => {
      posts.push(r.request().postData()!);
      return r.abort();
    },
  });
  await page.getByLabel("Environment name").fill(environment);
  await button(page, "Open environment").click();
  await expect(button(page, "Delete " + name)).toBeVisible();
  await fits(page);
  await create(page, "new", "value");
  await button(page, "Edit as JSON string").click();
  await page.getByLabel("Value as JSON string").fill('"value\\r\\n"');
  await button(page, "Review change").click();
  await fits(page);
  await button(page, "Confirm save").click();
  await expect(retry(page)).toBeVisible();
  expect(JSON.parse(posts[0]!)).toEqual({
    value: "value\r\n",
    version: "12",
    request_id: expect.any(String),
  });
  for (const colorScheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme });
    await fits(page);
  }
});

test("a large settings revision remains readable alongside editable rows", async ({ page }) => {
  const later = { ...row, version: 10_000_000_000 };
  await open(page, path, {
    [path]: mock({ items: [{ ...row, name: "FIRST" }, later] }),
    [target]: mock({ ...later, value: "eu" }),
  });
  await expect(button(page, "Delete FIRST")).toBeEnabled();
  await button(page, "Show TARGET").click();
  await expect(page.getByText('"eu"', { exact: true })).toBeVisible();
  await expect(page.getByText(/accepts at most ten digits/)).toBeVisible();
  await expect(button(page, "Delete TARGET")).toHaveCount(0);
  await expect(button(page, "Replace value")).toHaveCount(0);
});
