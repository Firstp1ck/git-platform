import { expect, test, type Page, type Route } from "@playwright/test";
import fixtures from "../../docs/fixtures/responses.json" with { type: "json" };

const repo = "/repos/7";
const pull = repo + "/pulls/42";
const discussion = pull + "?tab=discussion";
const replies: Record<string, unknown> = {
  "/session": fixtures.session,
  "/repos": fixtures.repos,
  [repo]: fixtures.repo,
  [repo + "/branches"]: fixtures.branches,
  [repo + "/tree"]: fixtures.tree,
  [repo + "/blob"]: fixtures.blob,
  [repo + "/pulls"]: fixtures.pulls,
  [pull]: fixtures.detail,
  [pull + "/files"]: fixtures.files,
  [pull + "/patch"]: fixtures.patch,
};
type Handler = (route: Route, query: URLSearchParams) => Promise<void>;
const failure = (route: Route, status: number, code: string) =>
  route.fulfill({ status, json: { code, detail: "Rejected " + code } });
async function open(page: Page, url: string, handlers: Record<string, Handler> = {}) {
  await page.route("**/*", async (route) => {
    const request = route.request();
    const { origin, pathname, searchParams } = new URL(request.url());
    expect(origin).toBe("http://127.0.0.1:8000");
    if (!pathname.startsWith("/api/")) {
      if (/^\/assets\/[\w.-]+$/.test(pathname)) return route.fulfill({ path: "dist" + pathname });
      return route.fulfill({ path: "dist/index.html" });
    }
    if (request.method() === "POST") {
      expect(request.headers()["x-csrftoken"]).toBe(fixtures.session.csrf);
      expect(request.headers().origin).toBe(origin);
    }
    const path = pathname.slice("/api/v1".length);
    const handler = handlers[path];
    if (handler) return handler(route, searchParams);
    expect(request.method()).toBe("GET");
    expect(replies[path]).toBeDefined();
    await route.fulfill({ json: replies[path] });
  });
  await page.goto(url);
}
async function fits(page: Page) {
  await page.evaluate(() => document.fonts.ready);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
}
async function capture(page: Page, name: string) {
  await fits(page);
  if (process.env.CAPTURE_UI)
    await page.screenshot({ path: "test-results/" + name + ".png", fullPage: true });
}

test("keyboard sign-in, conflict, empty repository, refresh, sign out", async ({ page }) => {
  let created = false;
  let pushed = false;
  await open(page, "/", {
    "/session": (route) => route.fulfill({ json: fixtures.logout }),
    "/login": (route) => route.fulfill({ json: fixtures.session }),
    "/logout": (route) => route.fulfill({ json: fixtures.logout }),
    "/repos": async (route) => {
      if (route.request().method() === "GET") return route.fulfill({ json: { items: [] } });
      if (!created) {
        created = true;
        return failure(route, 409, "repo_exists");
      }
      await route.fulfill({ json: fixtures.repo });
    },
    [repo + "/branches"]: async (route) => {
      await route.fulfill({ json: pushed ? fixtures.branches : { items: [] } });
      pushed = true;
    },
  });
  await expect(page.getByLabel("Username")).toBeVisible();
  await capture(page, "login");
  await page.keyboard.press("Tab");
  await expect(page.getByLabel("Username")).toBeFocused();
  await page.keyboard.type("lab");
  await page.keyboard.press("Tab");
  await page.keyboard.type("fixture-only");
  await page.keyboard.press("Enter");
  await page.getByText("New repository").click();
  const field = page.getByLabel("Repository name");
  await field.fill("taken");
  await page.getByText("Create repository").click();
  await expect(page.getByRole("alert")).toContainText("repo_exists");
  await expect(field).toHaveValue("taken");
  await field.fill("relay");
  await page.getByText("Create repository").click();
  await expect(page.getByText(/git push/)).toHaveText(
    `git push ${fixtures.repo.clone_url} HEAD:main`,
  );
  await page.getByText("Refresh").click();
  await expect(page.getByText("notes.txt")).toBeVisible();
  await page.getByText("Sign out").click();
  await expect(page.getByLabel("Username")).toBeVisible();
  await expect(page.getByText("notes.txt")).toHaveCount(0);
});
test("nested branch paths, failed load, clipboard fallback, Back and Forward", async ({ page }) => {
  let fail = true;
  await open(page, repo, {
    [repo + "/tree"]: async (route, query) => {
      if (fail) {
        fail = false;
        return route.fulfill({ status: 503, body: "offline" });
      }
      return route.fulfill({
        json: query.get("path")
          ? fixtures.tree
          : { ...fixtures.tree, items: [{ name: "dir #1", kind: "tree" }] },
      });
    },
    [repo + "/blob"]: async (route, query) => {
      expect(query.get("ref")).toBe("fix/http");
      expect(query.get("path")).toBe("dir #1/notes.txt");
      return route.fulfill({ json: fixtures.blob });
    },
  });
  await expect(page.getByRole("alert")).toContainText("503");
  await page.getByText("Retry").click();
  await page.getByText("dir #1").click();
  await expect(page.getByRole("link", { name: "notes.txt" })).toBeVisible();
  await page.getByLabel("Branch", { exact: true }).selectOption("fix/http");
  await expect(page.getByRole("link", { name: "notes.txt" })).toHaveAttribute(
    "href",
    /ref=fix%2Fhttp/,
  );
  await page.getByText("notes.txt").click();
  await expect(page.getByRole("region")).toContainText("after");
  await expect(page.getByText(fixtures.blob.oid)).toBeVisible();
  await page.evaluate(() => {
    Object.defineProperty(navigator, "clipboard", { value: undefined });
  });
  await page.getByLabel("Copy clone URL").click();
  await expect(page.getByText(/copy it manually/)).toBeVisible();
  await capture(page, "code");
  await page.goBack();
  await expect(page.getByRole("link", { name: "notes.txt" })).toBeVisible();
  await page.goForward();
  await expect(page.getByRole("region")).toContainText("after");
  await page.getByRole("link", { name: "Pull requests", exact: true }).click();
  await page.getByText("New pull request").click();
  await expect(page.getByLabel("From")).toHaveValue("fix/http");
});
test("validation retains title and uncertain PR creation replays exactly once", async ({
  page,
}) => {
  const attempts: unknown[] = [];
  await open(page, repo + "/pulls/new?ref=main", {
    [repo + "/pulls"]: async (route) => {
      attempts.push(route.request().postDataJSON());
      if (attempts.length === 1) return route.abort();
      await route.fulfill({ json: fixtures.pull });
    },
  });
  await page.getByLabel("Title").fill("Update notes");
  await page.getByText("Create pull request").click();
  await expect(page.getByRole("alert")).toContainText("different branches");
  await page.getByLabel("From").selectOption("fix/http");
  await page.getByText("Create pull request").click();
  await page.getByText("Retry creation").click();
  await expect(page.getByRole("heading", { name: /Update notes/ })).toBeVisible();
  expect(attempts).toHaveLength(2);
  expect(attempts[0]).toMatchObject({
    title: "Update notes",
    head: "fix/http",
    base: "main",
    request_id: expect.any(String),
  });
  expect(attempts[1]).toEqual(attempts[0]);
});
test("reader review, comment retry, reload and lost access", async ({ page }) => {
  const attempts: Record<string, string>[] = [];
  let denied = false;
  const comments: (typeof fixtures.comment)[] = [];
  await open(page, discussion, {
    [repo]: (route) => route.fulfill({ json: { ...fixtures.repo, role: "reader" } }),
    [pull]: (route) => route.fulfill({ json: { ...fixtures.detail, comments } }),
    [pull + "/files"]: (route) =>
      denied
        ? failure(route, 404, "repository_not_found")
        : route.fulfill({ json: fixtures.files }),
    [pull + "/comments"]: async (route) => {
      attempts.push(route.request().postDataJSON());
      if (attempts.length === 1) {
        comments.push(fixtures.comment);
        return route.abort();
      }
      await route.fulfill({ json: fixtures.comment });
    },
  });
  const field = page.getByLabel("Comment", { exact: true });
  await field.fill(fixtures.comment.body);
  await page.getByText(/Changed files/).click();
  await expect(page.getByRole("region")).toContainText("+after");
  await page.getByText(/Discussion \(/).click();
  await expect(field).toHaveValue(fixtures.comment.body);
  await page.getByText("Post comment").click();
  await expect(page.getByText(/result is uncertain/)).toBeVisible();
  await expect(field).toHaveJSProperty("readOnly", true);
  await page.getByText("Retry comment").click();
  await expect(page.getByText("Comment posted.")).toBeVisible();
  expect(attempts).toHaveLength(2);
  expect(attempts[1]).toEqual(attempts[0]);
  expect(attempts[1]).toMatchObject({
    body: fixtures.comment.body,
    request_id: expect.any(String),
    head_oid: fixtures.comment.head_oid,
    base_oid: fixtures.comment.base_oid,
  });
  await page.reload();
  await expect(page.getByText(fixtures.comment.body)).toHaveCount(1);
  await expect(page.getByText("alex")).toBeVisible();
  await field.fill("private draft");
  await capture(page, "discussion");
  denied = true;
  await page.getByText("Refresh comparison").click();
  await expect(page.getByText("Repository unavailable")).toBeVisible();
  await expect(field).toHaveCount(0);
  await expect(page.getByText(fixtures.comment.body)).toHaveCount(0);
});

test("changed or missing revisions require explicit refresh and draft review", async ({ page }) => {
  let state: "old" | "gone" | "new" = "old";
  const revision = { ...fixtures.files.revision, head_oid: "a".repeat(40) };
  let posts = 0;
  await open(page, discussion, {
    [pull + "/files"]: (route) =>
      state === "gone"
        ? failure(route, 409, "comparison_unavailable")
        : route.fulfill({
            json: state === "old" ? fixtures.files : { ...fixtures.files, revision },
          }),
    [pull + "/comments"]: async (route) => {
      posts++;
      if (posts === 1) return route.fulfill({ status: 409, json: fixtures.error });
      expect(route.request().postDataJSON().head_oid).toBe(revision.head_oid);
      await route.fulfill({
        json: { ...fixtures.comment, id: 2, head_oid: revision.head_oid, body: "Check this" },
      });
    },
  });
  const field = page.getByLabel("Comment", { exact: true });
  const button = page.getByText("Post comment");
  await field.fill("Check this");
  await button.click();
  await expect(button).toBeDisabled();
  await expect(page.getByRole("alert")).toContainText("branches changed");
  state = "gone";
  await page.getByText("Refresh comparison").click();
  await expect(page.getByRole("alert")).toContainText("comparison_unavailable");
  await expect(page.getByText(fixtures.comment.body)).toBeVisible();
  await expect(field).toHaveValue("Check this");
  state = "new";
  await page.getByText("Refresh comparison").click();
  await expect(page.getByText("Use refreshed revision")).toBeVisible();
  await expect(button).toBeDisabled();
  await page.getByText("Use refreshed revision").click();
  await button.click();
  await expect(page.getByText("Comment posted.")).toBeVisible();
  expect(posts).toBe(2);
});

test("delayed file selection, independent gutters and history", async ({ page }) => {
  const list = ["src/transport/http.ts", "notes.txt", "docs/guide.md"];
  const revision = { ...fixtures.files.revision, merge_base_oid: "b".repeat(40) };
  let release!: () => void;
  const first = new Promise<void>((resolve) => {
    release = resolve;
  });
  await open(page, pull, {
    [pull + "/files"]: (route) => route.fulfill({ json: { files: list, revision } }),
    [pull + "/patch"]: async (route, query) => {
      expect(query.get("head_oid")).toBe(revision.head_oid);
      expect(query.get("base_oid")).toBe(revision.base_oid);
      if (query.get("path") === list[0]) {
        await first;
        return route.fulfill({ json: { kind: "text", text: "old mode 100644\nnew mode 100755" } });
      }
      return route.fulfill({ json: fixtures.patch });
    },
  });
  await expect(page.getByText("Loading patch…")).toBeVisible();
  await page.getByText("Next").click();
  await expect(page.getByRole("region")).toContainText("+after");
  release();
  await expect(page.getByRole("region")).toContainText("+after");
  await expect(page.getByText("bbbbbbbb").first()).toBeVisible();
  await capture(page, "review");
  await page.goBack();
  await expect(page.getByRole("region")).toContainText("new mode");
  await page.goForward();
  await expect(page.getByRole("region")).toContainText("+after");
  await page.reload();
  await expect(page.getByRole("region")).toContainText("+after");
});
test("long paths and reduced motion on mobile", async ({ page }) => {
  const path = "src/" + "a".repeat(110) + "/notes.txt";
  await page.setViewportSize({ width: 320, height: 710 });
  await page.emulateMedia({ reducedMotion: "reduce" });
  await open(page, pull, {
    [pull + "/files"]: (route) =>
      route.fulfill({ json: { ...fixtures.files, files: [path, "other.txt"] } }),
    [pull + "/patch"]: (route) =>
      route.fulfill({
        json: { kind: "text", text: fixtures.patch.text.replace("after", "x".repeat(300)) },
      }),
  });
  await expect(page.getByRole("region")).toBeVisible();
  await capture(page, "phone");
  await page.getByText("Files (2)", { exact: true }).focus();
  await page.keyboard.press("Enter");
  await expect(page.getByText("other.txt")).toBeVisible();
  await fits(page);
  await page.getByText("other.txt").click();
  await expect(page.getByRole("heading", { name: "other.txt" })).toBeVisible();
  await expect(page.getByRole("navigation", { name: "Changed file index" })).toBeHidden();
  await page.setViewportSize({ width: 640, height: 410 });
  await capture(page, "narrow");
});

test("scrolling a wide patch keeps gutters in place and tabs preserve the reading position", async ({
  page,
}) => {
  const text = "@@ -1,220 +1,220 @@\n" + (" " + "x".repeat(230) + "\n").repeat(220);
  await open(page, pull, {
    [pull + "/patch"]: (route) => route.fulfill({ json: { kind: "text", text } }),
  });
  const region = page.getByRole("region");
  await expect(region).toBeVisible();
  const x = await region
    .locator("[aria-hidden=true]")
    .first()
    .evaluate((element) => element.getBoundingClientRect().x);
  await region.evaluate((element) => {
    element.scrollLeft = 500;
    window.scrollTo(0, 1200);
  });
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(1200);
  expect(
    await region
      .locator("[aria-hidden=true]")
      .first()
      .evaluate((element) => element.getBoundingClientRect().x),
  ).toBe(x);
  await page.getByText(/Discussion \(/).click();
  await expect(page.getByLabel("Comment")).toBeVisible();
  await page.getByText(/Changed files/).click();
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(1200);
  expect(await region.evaluate((element) => element.scrollLeft)).toBe(500);
});

test("pending submission suppresses duplicates and expiry clears the private view", async ({
  page,
}) => {
  let release!: () => void;
  let requests = 0,
    expired = false;
  const wait = new Promise<void>((resolve) => {
    release = resolve;
  });
  await open(page, discussion, {
    "/session": (route) => route.fulfill({ json: expired ? fixtures.logout : fixtures.session }),
    [pull + "/comments"]: async (route) => {
      requests++;
      await wait;
      expired = true;
      await failure(route, 401, "auth_required");
    },
  });
  const field = page.getByLabel("Comment");
  await field.fill("private draft");
  const submit = page.getByText("Post comment");
  await expect(submit).toBeEnabled();
  await submit.evaluate((button) => {
    const form = button.closest("form")!;
    form.requestSubmit();
    form.requestSubmit();
  });
  await expect(page.getByText("Posting…")).toBeDisabled();
  await expect.poll(() => requests).toBe(1);
  release();
  await expect(page.getByLabel("Username")).toBeVisible();
  await expect(field).toHaveCount(0);
  await expect(page.getByText(fixtures.comment.body)).toHaveCount(0);
  expect(requests).toBe(1);
});
test("readers can inspect pull requests and do not see creation controls", async ({ page }) => {
  await open(page, repo, {
    [repo]: (route) => route.fulfill({ json: { ...fixtures.repo, role: "reader" } }),
    [repo + "/branches"]: (route) =>
      route.fulfill({ json: { items: [fixtures.branches.items[1]] } }),
    [repo + "/blob"]: (route) =>
      route.fulfill({ json: { ...fixtures.blob, kind: "too_large", text: null } }),
    [pull + "/files"]: (route) => route.fulfill({ json: { ...fixtures.files, files: [] } }),
  });
  await expect(page.getByLabel("Branch")).toHaveValue("fix/http");
  await expect(page.getByText(/no main branch/)).toBeVisible();
  await page.getByText("notes.txt").click();
  await expect(page.getByText(/512 KiB/)).toBeVisible();
  await expect(page.getByText("New pull request")).toHaveCount(0);
  await page.getByText("Pull requests").click();
  await page.getByText(/Update notes/).waitFor();
  await expect(page.getByText("New pull request")).toHaveCount(0);
  await page.getByText(/Update notes/).click();
  await expect(page.getByText(/no differences/)).toBeVisible();
  await page.getByText(/Discussion \(/).click();
  await expect(page.getByText("Post comment")).toBeEnabled();
});
test("a rejected comment remains editable and uncertain replay stays on the original tips", async ({
  page,
}) => {
  const attempts: unknown[] = [];
  let moved = false;
  await open(page, discussion, {
    [pull + "/files"]: (route) =>
      route.fulfill({
        json: {
          ...fixtures.files,
          revision: {
            ...fixtures.files.revision,
            head_oid: moved ? "a".repeat(40) : fixtures.comment.head_oid,
          },
        },
      }),
    [pull + "/comments"]: async (route) => {
      attempts.push(route.request().postDataJSON());
      if (attempts.length === 1) return failure(route, 400, "invalid_input");
      if (attempts.length === 2) return route.fulfill({ status: 503, body: "service unavailable" });
      await route.fulfill({ json: { ...fixtures.comment, id: 2, body: "revised" } });
    },
  });
  const field = page.getByLabel("Comment");
  await field.fill("first attempt");
  await page.getByText("Post comment").click();
  await expect(page.getByRole("alert")).toContainText("invalid_input");
  await expect(field).toHaveValue("first attempt");
  await expect(page.getByText("Comment posted.")).toHaveCount(0);
  await field.fill("revised");
  await page.getByText("Post comment").click();
  await expect(page.getByText("Retry comment")).toBeVisible();
  moved = true;
  await page.getByText("Refresh comparison").click();
  await expect(page.getByText("aaaaaaaa")).toBeVisible();
  await page.getByText("Retry comment").click();
  await expect(page.getByText("Comment posted.")).toBeVisible();
  expect(attempts).toHaveLength(3);
  expect(attempts[1]).toMatchObject({ head_oid: fixtures.comment.head_oid, body: "revised" });
  expect(attempts[2]).toEqual(attempts[1]);
});

test("source stays literal and long identifiers reflow on a phone", async ({ page }) => {
  const name = "a".repeat(64);
  const ref = "feature/" + name;
  await page.setViewportSize({ width: 320, height: 720 });
  await open(page, repo + "?view=blob&path=" + name + "&ref=" + encodeURIComponent(ref), {
    [repo]: (route) =>
      route.fulfill({
        json: {
          ...fixtures.repo,
          owner: name,
          name,
          clone_url: "http://127.0.0.1:8000/git/" + name + "/" + name + ".git",
        },
      }),
    [repo + "/branches"]: (route) =>
      route.fulfill({ json: { items: [{ name: ref, oid: fixtures.blob.oid }] } }),
    [repo + "/blob"]: (route) =>
      route.fulfill({
        json: { ...fixtures.blob, text: "<button>Repository content</button>" + name },
      }),
  });
  await expect(page.getByRole("region")).toContainText("<button>");
  await expect(page.getByRole("button", { name: "Repository content" })).toHaveCount(0);
  await fits(page);
});

test("an unresolved comment can replay after its source branch disappears", async ({ page }) => {
  let missing = false;
  const attempts: unknown[] = [];
  await open(page, discussion, {
    [pull + "/files"]: (route) =>
      missing
        ? failure(route, 409, "comparison_unavailable")
        : route.fulfill({ json: fixtures.files }),
    [pull + "/comments"]: async (route) => {
      attempts.push(route.request().postDataJSON());
      if (attempts.length === 1) return route.abort();
      await route.fulfill({ json: { ...fixtures.comment, id: 3, body: "Before deletion" } });
    },
  });
  await page.getByLabel("Comment").fill("Before deletion");
  await page.getByText("Post comment").click();
  await expect(page.getByText("Retry comment")).toBeVisible();
  missing = true;
  await page.getByText("Refresh comparison").click();
  await expect(page.getByRole("alert")).toContainText("comparison_unavailable");
  const retry = page.getByText("Retry comment");
  await expect(retry).toBeEnabled({ timeout: 1000 });
  await retry.click();
  await expect(page.getByText("Comment posted.")).toBeVisible();
  expect(attempts[1]).toEqual(attempts[0]);
  await expect(page.getByText("Post comment")).toBeDisabled();
});

test("drafts start only when a comparison is available", async ({ page }) => {
  let release!: () => void;
  const pending = new Promise<void>((resolve) => {
    release = resolve;
  });
  let loaded = false;
  await open(page, discussion, {
    [pull + "/files"]: async (route) => {
      await pending;
      const revision = loaded
        ? { ...fixtures.files.revision, head_oid: "a".repeat(40) }
        : fixtures.files.revision;
      loaded = true;
      await route.fulfill({ json: { ...fixtures.files, revision } });
    },
  });
  const field = page.getByLabel("Comment", { exact: true });
  try {
    await expect(field).toBeVisible();
    await expect(field).not.toBeEditable({ timeout: 1000 });
  } finally {
    release();
  }
  await field.fill("First comparison");
  await page.getByText("Refresh comparison").click();
  await expect(page.getByText("Use refreshed revision")).toBeVisible();
  await expect(page.getByText("Post comment")).toBeDisabled();
});
