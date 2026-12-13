import { expect, test, type Route } from "@playwright/test";
import sample from "../../wiki/fixtures/personal-discovery.json" with { type: "json" };
import fixtures from "../../wiki/fixtures/responses.json" with { type: "json" };
import { capture, failure, fits, open, repo } from "./fixtures";
const send = (json: unknown) => (r: Route) => r.fulfill({ json });
const empty = { page: 1, next: null, total: 0, unknown: 0, items: [] };

test("home login, visible chips, independent filter removal, history and Stars", async ({
  page,
}) => {
  const home = "/?q=guide&language=python&page=2";
  const queries: string[] = [];
  await open(page, home, {
    "/session": send(fixtures.logout),
    "/login": send(fixtures.session),
    "/library": (r, q) => {
      queries.push(q.toString());
      return r.fulfill({
        json: q.has("page")
          ? { ...sample.python, page: 2, total: 26 }
          : q.has("language")
            ? sample.python
            : sample.library,
      });
    },
    "/library/stars": (r, q) => {
      if (q.has("ownership"))
        expect(Object.fromEntries(q)).toEqual({
          q: " a+b? ",
          sort: "changed",
          owner: "alex",
          ownership: "others",
          role: "visitor",
          visibility: "public",
          kind: "fork",
          language: "rust",
          days: "30",
          min_stars: "1",
        });
      return r.fulfill({ json: sample.stars });
    },
  });
  await page.getByLabel("Username").fill("lab");
  await page.getByLabel("Password").fill("fixture-only");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(home);
  await expect(page.getByText(/1 estimate missing/)).toBeVisible();
  const results = page.getByRole("region", { name: "Repository results" });
  await page.getByRole("link", { name: "Previous" }).press("Enter");
  await expect(results).toBeFocused();
  await expect(page.locator(".library-entry").first()).toBeVisible();
  await page.keyboard.press("Tab");
  await expect(page.locator(".library-entry").first()).toBeFocused();
  await expect(page).toHaveURL("/?q=guide&language=python");
  await page.goBack();
  await page.getByRole("link", { name: /Remove Language/ }).press("Enter");
  await expect(results).toBeFocused();
  await expect(page).toHaveURL("/?q=guide");
  await expect(page.getByText("Language estimate unavailable")).toBeVisible();
  expect(queries).toContain("q=guide&language=python&page=2");
  await page.goBack();
  await expect(page.getByText(/26 repositories · Page 2/)).toBeVisible();
  await page.goForward();
  await expect(page.getByRole("searchbox")).toHaveValue("guide");
  await page.getByRole("link", { name: "Stars", exact: true }).click();
  await expect(page.getByLabel("Sort by")).toHaveValue("starred");
  await page.getByRole("searchbox").fill(" a+b? ");
  await page.getByRole("button", { name: "Filters" }).click();
  await page.getByLabel("Exact owner").fill("alex");
  for (const [name, value] of Object.entries({
    "Sort by": "changed",
    Ownership: "others",
    Role: "visitor",
    Visibility: "public",
    Kind: "fork",
    Language: "rust",
    "Changed within": "30",
  }))
    await page.getByRole("combobox", { name, exact: true }).selectOption(value);
  await page.getByLabel("Minimum stars").fill("01");
  await page.getByRole("button", { name: "Search", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("leading zeros");
  await page.getByLabel("Minimum stars").fill("1");
  await page.getByRole("button", { name: "Search", exact: true }).press("Enter");
  await expect(results).toBeFocused();
  await expect(page.getByLabel("Exact owner", { exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: /Remove Ownership/ })).toBeVisible();
  await expect(page.getByRole("link", { name: /example.*visitor/ })).toBeVisible();
  await capture(page, "personal-library");
  await page.setViewportSize({ width: 320, height: 850 });
  await capture(page, "personal-library-phone");
  await page.getByText("Clear filters").click();
  await expect(page).toHaveURL("/starred");
});

test("explicit legacy list fallback, invalid links and old cursor links", async ({ page }) => {
  const reads: string[] = [];
  await open(page, "/?sort=name", {
    "/repos": (r) => {
      reads.push("repos");
      return r.fulfill({ json: fixtures.repos });
    },
    "/starred": (r, q) => {
      reads.push(q.toString());
      return r.fulfill({ json: { ...fixtures.repos, next: null } });
    },
  });
  await page.getByRole("link", { name: "Open the unfiltered list" }).click();
  await expect(page.getByText("relay")).toBeVisible();
  await page.goto("/starred?page=2");
  await expect(page.getByRole("alert")).toContainText("unfiltered");
  await page.goto("/starred?before=9&q=test");
  await expect(page.getByRole("alert")).toContainText("cursor");
  await page.goto("/starred?before=9");
  await expect(page.getByText("relay")).toBeVisible();
  await page.getByRole("link", { name: "Newest" }).click();
  await expect(page.getByText(/original list only/)).toBeVisible();
  await expect(page.getByText("relay")).toBeVisible();
  expect(reads).toEqual(["repos", "before=9", ""]);
  await page.goto("/starred?before=9");
  const search = page.getByRole("searchbox");
  await search.fill("relay");
  await search.press("Enter");
  const fallback = page.getByRole("link", { name: "Open the unfiltered list" });
  await expect(fallback).toBeVisible();
  await expect(page.getByRole("region", { name: "Repository results" })).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(fallback).toBeFocused();
});

test("a full page preserves sorting on Next and reports an empty page after changes", async ({
  page,
}) => {
  const items = Array.from({ length: 25 }, (_, i) => ({
    ...sample.stars.items[0],
    repo: { ...fixtures.repo, id: 30 + i, name: "project-" + i },
  }));
  await open(page, "/starred?sort=name&owner=lab", {
    "/library/stars": (r, q) =>
      r.fulfill({
        json: q.has("page")
          ? { ...empty, total: 25, page: 2 }
          : { ...empty, total: 26, items, next: 2 },
      }),
  });
  await page.getByRole("link", { name: "Next" }).click();
  await expect(page).toHaveURL("/starred?sort=name&owner=lab&page=2");
  await expect(page.getByText("No repositories on this page")).toBeVisible();
  await page.getByText("First page").click();
  await expect(page.getByText("project-0", { exact: true })).toBeVisible();
  await expect(page.getByText("project-24", { exact: true })).toBeVisible();
});

test("Feed distinguishes overlap, incomplete coverage, empty and failed reads", async ({
  page,
}) => {
  let read = 0;
  await open(page, "/feed", {
    "/feed": (r) => {
      read++;
      if (read === 1) return failure(r, 503, "service_unavailable");
      if (read === 2) return r.fulfill({ json: sample.feed });
      return r.fulfill({
        json: { ...sample.feed, items: [], unknown_candidates: read === 3 ? 2 : 0 },
      });
    },
  });
  await page.getByText("Retry").click();
  await expect(page.getByText(/You use Python and TypeScript/)).toBeVisible();
  await expect(page.getByRole("link", { name: /parser/ })).toHaveAttribute("href", "/repos/11");
  await capture(page, "personal-feed");
  await page.reload();
  await expect(page.getByText(/2 potential suggestions/)).toBeVisible();
  await page.reload();
  await expect(page.getByText(/No language matches/)).toBeVisible();
  await expect(page.getByText(/Incomplete language/)).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Browse public repositories" })).toHaveAttribute(
    "href",
    "/explore",
  );
});

test("keyboard switcher searches beyond 15, drops superseded results and reloads each open", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 850 });
  const latest = Array.from({ length: 15 }, (_, i) => ({
    ...sample.stars.items[0],
    repo: { ...fixtures.repo, id: 1 + i, name: "project-" + (1 + i) },
  }));
  const held = Promise.withResolvers<void>();
  let opens = 0;
  await open(page, repo, {
    "/recent": async (r, q) => {
      if (q.get("q") === "old") await held.promise;
      if (q.get("q") === "example")
        return r.fulfill({ json: { items: sample.stars.items, more: false } });
      if (!q.has("q") && ++opens > 1) return r.fulfill({ json: { items: [], more: false } });
      return r.fulfill({ json: { items: latest, more: true } });
    },
  });
  const toggle = page.getByRole("button", { name: "Switch repository" });
  const input = page.getByRole("searchbox");
  await toggle.press("Enter");
  await expect(input).toBeFocused();
  const panel = page.getByRole("region", { name: "Recent repositories" });
  await expect(panel.getByRole("link")).toHaveCount(15);
  await expect(panel.getByRole("link").nth(6)).toContainText("Current");
  await input.fill("old");
  await expect(panel.getByRole("link")).toHaveCount(0);
  await input.fill("example");
  await expect(panel.getByText("example")).toBeVisible();
  held.resolve();
  await capture(page, "personal-switch-phone");
  await expect(panel.getByRole("link")).toHaveCount(1);
  await input.press("Escape");
  await expect(toggle).toBeFocused();
  await expect(panel).toHaveCount(0);
  await toggle.press("Enter");
  await expect(page.getByText(/No memberships/)).toBeVisible();
  await page.getByRole("button", { name: "Close switcher" }).click();
  await expect(toggle).toBeFocused();
  expect(opens).toBe(2);
});

test("one revision supplies inert Markdown and files, jump focuses files, refresh replaces both", async ({
  page,
}) => {
  const path = repo + "/overview";
  let count = 0;
  const text =
    sample.overview.readme.text + '<img src="https://bad.invalid">\n' + "Body\n".repeat(100);
  await open(page, repo, {
    [path]: (r, q) => {
      expect(q.toString()).toBe("ref=main");
      return r.fulfill({
        json:
          ++count === 3
            ? { ...sample.skipped, items: [{ name: "README.md", kind: "blob" }] }
            : count === 2
              ? sample.skipped
              : { ...sample.overview, readme: { ...sample.overview.readme, text } },
      });
    },
    [repo + "/tree"]: (r) => failure(r, 503, "unexpected_request"),
  });
  await expect(page.getByRole("heading", { name: "Guide" })).toBeVisible();
  await expect(page.locator("article pre")).toHaveText("make check");
  await expect(page.locator("article")).toContainText("<img");
  await expect(page.locator("article img")).toHaveCount(0);
  await expect(page.getByText(sample.overview.oid)).toBeVisible();
  const file = page.getByRole("link", { name: "index.ts" });
  await expect(file).not.toBeInViewport();
  await page.getByRole("link", { name: "Jump to files" }).press("Enter");
  await expect(page.locator("#files")).toBeFocused();
  await expect(file).toBeInViewport();
  await page.getByRole("button", { name: "Refresh", exact: true }).click();
  await expect(page.getByText(/Only regular files/)).toBeVisible();
  await expect(page.getByText(sample.skipped.oid)).toBeVisible();
  await expect(file).toHaveCount(0);
  await expect(page.getByText("Guide")).toHaveCount(0);
  await page.getByRole("button", { name: "Refresh", exact: true }).click();
  await expect(page.locator("article")).toContainText("not valid UTF-8");
  await expect(page.getByRole("link", { name: "README.md", exact: true })).toBeVisible();
  expect(count).toBe(3);
});

test("branch denial and transient overview failure never fall back to tree", async ({ page }) => {
  let count = 0,
    trees = 0;
  await open(page, repo, {
    [repo + "/overview"]: (r) =>
      ++count === 1
        ? failure(r, 503, "service_unavailable")
        : count === 2
          ? failure(r, 404, "ref_not_found")
          : failure(r, 404, "repository_not_found"),
    [repo + "/tree"]: (r) => {
      trees++;
      return r.fulfill({ json: fixtures.tree });
    },
  });
  await page.getByText("Retry").click();
  await expect(page.getByRole("alert")).toContainText("branch no longer exists");
  await page.getByText("Retry").click();
  await expect(page.getByText("Repository unavailable")).toBeVisible();
  expect(trees).toBe(0);
});

test("recover recent search without reopening, then discard it on access loss", async ({
  page,
}) => {
  let reads = 0,
    allowed = true;
  await open(page, repo, {
    [repo]: (r) =>
      allowed ? r.fulfill({ json: fixtures.repo }) : failure(r, 404, "repository_not_found"),
    "/recent": (r, q) => {
      if (!q.has("q")) return r.fulfill({ json: sample.recent });
      expect(q.get("q")).toBe("guide");
      return ++reads === 1
        ? failure(r, 503, "service_unavailable")
        : r.fulfill({ json: { items: sample.python.items, more: false } });
    },
  });
  await page.getByRole("button", { name: "Switch repository" }).click();
  const input = page.getByRole("searchbox");
  await input.fill("guide");
  await page.getByRole("button", { name: "Retry", exact: true }).press("Enter");
  await expect(input).toBeFocused();
  await expect(input).toHaveValue("guide");
  await expect(page.getByRole("link", { name: /guide/ })).toBeVisible();
  await page.keyboard.press("Escape");
  const toggle = page.getByRole("button", { name: "Switch repository" });
  await expect(toggle).toBeFocused();
  await toggle.press("Enter");
  await input.fill("guide");
  await expect(page.getByRole("link", { name: /guide/ })).toBeVisible();
  allowed = false;
  await page.getByLabel("Refresh access").click();
  await expect(page.getByText("Repository unavailable")).toBeVisible();
  await expect(page.getByRole("link", { name: /guide/ })).toHaveCount(0);
  await expect(input).toHaveCount(0);
});

test("README and plain text reflow on a phone and at 200% zoom with reduced motion", async ({
  page,
}) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  let plain = false;
  const text = "# Installation\n  check   spacing\n" + "x".repeat(220);
  await open(page, repo, {
    [repo + "/overview"]: (r) =>
      r.fulfill({
        json: plain
          ? { ...sample.overview, readme: { name: "README", kind: "text", text } }
          : sample.overview,
      }),
  });
  await expect(page.getByRole("heading", { name: "Guide" })).toBeVisible();
  await capture(page, "personal-readme");
  await page.setViewportSize({ width: 320, height: 800 });
  await capture(page, "personal-readme-phone");
  plain = true;
  await page.getByRole("button", { name: "Refresh", exact: true }).click();
  await expect(page.locator("article pre")).toHaveText(text);
  await expect(page.getByRole("heading", { name: "Installation" })).toHaveCount(0);
  await fits(page);
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.evaluate(() => {
    document.body.style.zoom = "200%";
  });
  await fits(page);
  await page.getByRole("link", { name: "Jump to files" }).press("Enter");
  await expect(page.locator("#files")).toBeFocused();
});

test("failed library loads stay separate from empty collections and expired sessions", async ({
  page,
}) => {
  let read = 0,
    active = true;
  await open(page, "/", {
    "/session": (r) => r.fulfill({ json: active ? fixtures.session : fixtures.logout }),
    "/library": (r) => {
      if (++read === 1) return failure(r, 503, "service_unavailable");
      if (read === 2) return r.fulfill({ json: empty });
      if (read === 3) return r.fulfill({ json: empty });
      active = false;
      return failure(r, 401, "auth_required");
    },
  });
  await page.getByText("Retry", { exact: true }).click();
  await expect(page.getByText("No repositories yet")).toBeVisible();
  const search = page.getByRole("searchbox");
  await search.fill("held");
  await search.press("Enter");
  await expect(page.getByText("No matching repositories")).toBeVisible();
  await search.fill("expired");
  await search.press("Enter");
  await expect(page.getByLabel("Username")).toBeVisible();
  expect(new URL(page.url()).searchParams.get("next")).toBe("/?q=expired");
  await expect(search).toHaveCount(0);
});
