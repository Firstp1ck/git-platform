import { expect, test, type Page, type Route } from "@playwright/test";
import f from "../../wiki/fixtures/responses.json" with { type: "json" };
import { failure, fits, open, repo } from "./fixtures";

const actions = repo + "/actions";
const path = actions + "/caches";
const usage = path + "/usage";
const remove = path + "/8/delete";
const entry = {
  id: 8,
  key: "  <button>\n\\u000a\u202e" + "k".repeat(470) + "  ",
  scope: "refs/heads/" + "a".repeat(240),
  version: "b".repeat(64),
  size: 520,
  finalized_at: "2026-01-01T00:00:00Z",
  used_at: "2026-01-01T00:00:00Z",
  protected_until: "2026-01-01T00:10:00Z",
  expires_at: "2026-01-08T00:00:00Z",
  protected: false,
  expired: true,
};
const totals = {
  stored_count: 1,
  stored_bytes: 520,
  reserved_count: 1,
  reserved_bytes: 2048,
  entry_limit_bytes: 2048,
  repository_limit_bytes: 4096,
  repository_limit_entries: 512,
  installation_limit_bytes: 2048,
};
const reader = { ...f.repo, role: "reader", can_administer: false, can_push: false };
const visitor = { ...reader, role: "visitor", visibility: "public", can_collaborate: false };
const mock = (json: unknown) => (r: Route) => r.fulfill({ json });
const listing = { items: [entry], next: null };
const routes = {
  [actions]: mock({ items: [], next: null }),
  [path]: mock(listing),
  [usage]: mock(totals),
};
const button = (p: Page, name: string) => p.getByRole("button", { name, exact: true });
const link = (p: Page, name: string) => p.getByRole("link", { name, exact: true });
const review = (p: Page) => button(p, "Delete cache #8");
const submit = (p: Page) => button(p, "Confirm deletion");
const retry = (p: Page) => button(p, "Retry original request");
const refresh = (p: Page) => button(p, "Refresh caches");

test("members open Caches from Actions without eager reads and page back by URL", async ({
  page,
}) => {
  const reads: string[] = [];
  await open(page, actions, {
    ...routes,
    [repo]: mock(reader),
    [path]: (r, q) => {
      reads.push(q.toString());
      return mock(
        q.has("before")
          ? listing
          : {
              items: Array.from({ length: 50 }, (_, i) => ({
                ...entry,
                id: 58 - i,
                key: "new" + i,
              })),
              next: 9,
            },
      )(r);
    },
    [usage]: (r, q) => {
      expect(q.size).toBe(0);
      reads.push("usage");
      return mock({ ...totals, stored_count: 51 })(r);
    },
  });
  await expect(page.getByRole("heading", { name: "Actions", exact: true })).toBeVisible();
  await expect(link(page, "Caches")).toHaveAttribute("href", path);
  expect(reads).toEqual([]);
  await link(page, "Caches").press("Enter");
  await expect(page.getByText(/52 of 512/)).toBeVisible();
  await link(page, "Older").press("Enter");
  await expect(page).toHaveURL(path + "?before=9");
  await expect(page.getByText("Cache #8", { exact: true })).toBeVisible();
  await expect(page.getByText(/52 of 512/)).toBeVisible();
  await expect(page.getByRole("button", { name: /Delete cache/ })).toHaveCount(0);
  await page.goBack();
  await expect(page.getByText("Cache #58", { exact: true })).toBeVisible();
  expect(reads.filter((x) => x !== "usage")).toEqual(["", "before=9", ""]);
});

test("visitors and guests never fetch caches and sign-in keeps the cursor", async ({ page }) => {
  let guest = false;
  const reads: string[] = [];
  await open(page, actions, {
    [repo]: mock(visitor),
    "/session": (r) => mock(guest ? f.logout : f.session)(r),
    [path]: (r) => {
      reads.push("list");
      return routes[path]!(r);
    },
    [usage]: (r) => {
      reads.push("usage");
      return routes[usage]!(r);
    },
  });
  await expect(page.getByText(/Only repository members can view Actions policies/)).toBeVisible();
  await expect(link(page, "Caches")).toHaveCount(0);
  await page.goto(path);
  await expect(page.getByText(/Only repository members can view caches/)).toBeVisible();
  guest = true;
  await page.goto(path + "?before=15");
  await expect(page.getByRole("alert").getByRole("link", { name: "Sign in" })).toHaveAttribute(
    "href",
    "/login?next=" + encodeURIComponent(path + "?before=15"),
  );
  expect(reads).toEqual([]);
});

test("keyboard review preserves exact metadata and server protection at 320px", async ({
  page,
}) => {
  const posts: string[] = [];
  await open(page, path, {
    ...routes,
    [path]: mock({
      items: [
        {
          ...entry,
          id: 9,
          key: "   ",
          protected: true,
          expired: false,
          used_at: "2099-01-01T00:00:00Z",
          protected_until: "2099-01-01T00:10:00Z",
          expires_at: "2099-01-08T00:00:00Z",
        },
        entry,
      ],
      next: null,
    }),
    [remove]: (r) => {
      posts.push(r.request().postData()!);
      return mock({ id: 8 })(r);
    },
  });
  await expect(page.getByText(/Protected until/)).toBeVisible();
  await expect(page.locator("code.cache-text").first()).toHaveText(/^"   "$/);
  await expect(button(page, "Delete cache #9")).toHaveCount(0);
  await expect(page.getByText(/Expired after inactivity/)).toBeVisible();
  await review(page).press("Enter");
  await expect(button(page, "Cancel")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(review(page)).toBeFocused();
  await review(page).press("Enter");
  await page.keyboard.press("Enter");
  await expect(review(page)).toBeFocused();
  await review(page).press("Enter");
  const panel = page.getByRole("region", { name: "Delete cache #8?" });
  for (const text of [
    entry.scope,
    entry.version,
    "520 bytes",
    "rebuild",
    "<button>\\u000a\\\\u000a\\u202e",
  ])
    await expect(panel).toContainText(text);
  for (const width of [1280, 320]) {
    await page.setViewportSize({ width, height: 780 });
    for (const colorScheme of ["light", "dark"] as const) {
      await page.emulateMedia({ colorScheme });
      await fits(page);
    }
  }
  expect(posts).toEqual([]);
  await submit(page).press("Enter");
  await expect(page.getByText(/recorded deletion of cache #8/)).toBeVisible();
  expect(posts).toHaveLength(1);
  expect(JSON.parse(posts[0]!)).toEqual({ request_id: expect.stringMatching(/^[a-f0-9-]{36}$/) });
});

test("bad pages and totals fail independently and older servers explain missing support", async ({
  page,
}) => {
  let step = 0;
  await open(page, path, {
    [path]: (r) =>
      step === 0
        ? mock({ ...listing, next: 2 })(r)
        : step === 2
          ? failure(r, 404, "not_found")
          : routes[path]!(r),
    [usage]: (r) =>
      step === 1
        ? mock({ ...totals, reserved_bytes: 17 })(r)
        : step === 2
          ? failure(r, 404, "not_found")
          : routes[usage]!(r),
  });
  await expect(page.getByText(/Could not load cache entries/)).toBeVisible();
  await expect(page.getByText(/2 of 512/)).toBeVisible();
  await expect(review(page)).toHaveCount(0);
  step++;
  await refresh(page).click();
  await expect(page.getByText(/Could not load cache usage/)).toBeVisible();
  await expect(review(page)).toBeVisible();
  step++;
  await refresh(page).click();
  await expect(page.getByText(/Cache entries are unavailable on this server/)).toBeVisible();
  await expect(page.getByText(/Cache usage is unavailable on this server/)).toBeVisible();
});

test("a new lease requires fresh metadata before another review", async ({ page }) => {
  let leased = false;
  await open(page, path, {
    ...routes,
    [path]: (r) =>
      mock(
        leased ? { items: [{ ...entry, expired: false, protected: true }], next: null } : listing,
      )(r),
    [remove]: (r) => {
      leased = true;
      return failure(r, 409, "actions_cache_in_use");
    },
  });
  await review(page).click();
  await submit(page).click();
  await expect(page.getByText(/in use/)).toBeVisible();
  await expect(review(page)).toHaveCount(0);
  await refresh(page).click();
  await expect(page.getByText(/Protected until/)).toBeVisible();
  await expect(review(page)).toHaveCount(0);
});

test("lost reply stays locked through list outage, key reuse, CSRF renewal and invalid receipts", async ({
  page,
}) => {
  const posts: string[] = [];
  let load = 0;
  await open(page, path, {
    ...routes,
    [path]: (r) =>
      load === 1
        ? failure(r, 503, "service_unavailable")
        : load === 2
          ? mock({ items: [{ ...entry, id: 12 }], next: null })(r)
          : routes[path]!(r),
    [remove]: (r) => {
      posts.push(r.request().postData()!);
      switch (posts.length) {
        case 1:
          return r.abort();
        case 2:
          return mock({ id: 12 })(r);
        case 3:
          return failure(r, 403, "csrf_failed");
        case 4:
          return failure(r, 429, "rate_limit");
        case 5:
          return failure(r, 503, "recovery_required");
        default:
          return mock({ id: 8 })(r);
      }
    },
  });
  await review(page).click();
  await submit(page).click();
  await expect(retry(page)).toBeVisible();
  await link(page, "Back to Actions").click();
  await button(page, "Stay").click();
  load++;
  await refresh(page).click();
  await expect(page.getByText(/Could not load cache entries/)).toBeVisible();
  await expect(retry(page)).toBeVisible();
  load++;
  await refresh(page).click();
  await expect(page.getByText("Cache #12", { exact: true })).toBeVisible();
  await expect(button(page, "Delete cache #12")).toBeDisabled();
  expect(posts).toHaveLength(1);
  for (let n = 2; n <= 6; n++) {
    await retry(page).click();
    await expect.poll(() => posts.length).toBe(n);
    if (n < 6) await expect(retry(page)).toBeVisible();
  }
  await expect(page.getByText(/recorded deletion of cache #8/)).toBeVisible();
  expect(new Set(posts).size).toBe(1);
  await expect(page).toHaveURL(path);
});

test("permission checks hide recovery and a confirmed downgrade discards it", async ({ page }) => {
  let access: typeof reader | typeof f.repo = f.repo;
  let hold = false;
  let release!: () => void;
  const waiting = new Promise<void>((resolve) => {
    release = resolve;
  });
  let reads = 0;
  await open(page, path, {
    ...routes,
    [repo]: async (r) => {
      if (hold) await waiting;
      await mock(access)(r);
    },
    [path]: (r) => {
      reads++;
      return routes[path]!(r);
    },
    [usage]: (r) => {
      reads++;
      return routes[usage]!(r);
    },
    [remove]: (r) => r.abort(),
  });
  await expect(page.getByText(/2 of 512/)).toBeVisible();
  await review(page).click();
  await submit(page).click();
  await expect(retry(page)).toBeVisible();
  hold = true;
  await refresh(page).click();
  await expect(page.getByText("Access unconfirmed")).toBeVisible();
  await expect(page.locator("main")).not.toContainText(entry.version);
  await expect(retry(page)).toHaveCount(0);
  expect(reads).toBe(2);
  release();
  await expect(retry(page)).toBeVisible();
  access = reader;
  await refresh(page).click();
  await expect(page.getByText("Cache #8", { exact: true })).toBeVisible();
  await expect(retry(page)).toHaveCount(0);
  access = f.repo;
  await refresh(page).click();
  await expect(review(page)).toBeVisible();
  await expect(retry(page)).toHaveCount(0);
});

for (const deny of [usage, path])
  test("denied read clears both results for " + deny, async ({ page }) => {
    let denied = false;
    await open(page, path, {
      ...routes,
      [deny]: (r) => (denied ? failure(r, 403, "forbidden") : routes[deny]!(r)),
    });
    await expect(review(page)).toBeVisible();
    denied = true;
    await refresh(page).click();
    await expect(page.getByText(/Only repository members can view caches/)).toBeVisible();
    await expect(page.locator("main")).not.toContainText(entry.version);
    await expect(page.getByText(/2 of 512/)).toHaveCount(0);
  });

test("an old administrator reply cannot restore a discarded attempt", async ({ page }) => {
  let admin = true;
  let release!: () => void;
  const wait = new Promise<void>((resolve) => {
    release = resolve;
  });
  await open(page, path, {
    ...routes,
    [repo]: (r) => mock(admin ? f.repo : reader)(r),
    [remove]: async (r) => {
      await wait;
      await mock({ id: 8 })(r);
    },
  });
  await review(page).click();
  await submit(page).click();
  await expect(page.getByText(/Deleting cache #8/)).toBeVisible();
  admin = false;
  await refresh(page).click();
  await expect(page.getByText("Cache #8", { exact: true })).toBeVisible();
  await expect(review(page)).toHaveCount(0);
  admin = true;
  await refresh(page).click();
  await expect(review(page)).toBeVisible();
  const reply = page.waitForResponse((response) => response.url().endsWith(remove));
  release();
  await reply;
  await review(page).click();
  await expect(submit(page)).toBeVisible();
  await expect(page.getByText(/recorded deletion/)).toHaveCount(0);
});

test("paging keeps the original recovery when the cache disappears", async ({ page }) => {
  const posts: string[] = [];
  await open(page, path, {
    ...routes,
    [path]: (r, q) =>
      mock(q.has("before") ? { items: [], next: null } : { ...listing, next: 8 })(r),
    [remove]: (r) => {
      posts.push(r.request().postData()!);
      return mock(posts.length === 1 ? { id: "8" } : { id: 8 })(r);
    },
  });
  await review(page).click();
  await submit(page).click();
  await expect(retry(page)).toBeVisible();
  await link(page, "Older").click();
  await expect(page.getByText("No caches on this page.")).toBeVisible();
  await retry(page).click();
  await expect(page.getByText(/recorded deletion of cache #8/)).toBeVisible();
  expect(posts).toEqual([posts[0], posts[0]]);
});

test("a new account cannot retry the previous administrator's deletion", async ({ page }) => {
  let actor = "lab";
  const requests: string[] = [];
  await open(page, path, {
    ...routes,
    "/session": (r) => mock({ ...f.session, user: actor })(r),
    [path]: (r) =>
      mock({
        items: [{ ...entry, id: actor === "lab" ? 8 : 9, key: actor + "-dependencies" }],
        next: null,
      })(r),
    [remove]: (r) => {
      requests.push(r.request().postDataJSON().request_id);
      return r.abort();
    },
  });
  await review(page).click();
  await submit(page).click();
  await expect(retry(page)).toBeVisible();
  await expect(page.locator("main")).toContainText(requests[0]!);
  actor = "alex";
  await page.evaluate(() => {
    const channel = new BroadcastChannel("git-platform-session");
    channel.postMessage("changed");
    channel.close();
  });
  const main = page.locator("main");
  await expect(main).toContainText("alex-dependencies");
  await expect(main).not.toContainText("lab-dependencies");
  await expect(main).not.toContainText(requests[0]!);
  await expect(retry(page)).toHaveCount(0);
  await expect(button(page, "Delete cache #9")).toBeEnabled();
  expect(requests).toHaveLength(1);
});

test("a malformed cursor never requests the newest page by accident", async ({ page }) => {
  await open(page, path + "?before=4&before=5");
  await expect(page.getByText(/Invalid cache page/)).toBeVisible();
  await expect(link(page, "Newest")).toHaveAttribute("href", path);
});
