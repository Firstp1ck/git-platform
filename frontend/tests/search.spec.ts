import { expect, test } from "@playwright/test";
import sample from "../../docs/fixtures/collaboration.json" with { type: "json" };
import fixtures from "../../docs/fixtures/responses.json" with { type: "json" };
import { capture, failure, fits, open, repo } from "./fixtures";

const search = repo + "/search";
const route = search + "?ref=fix%2Fhttp&q=after";
const file =
  repo + "?view=blob&ref=fix%2Fhttp&path=notes.txt&line=2&q=after&oid=" + sample.search.oid;
const next = "b".repeat(40);

test("keyboard search opens a real scroll target without a DOM node per line and restores history", async ({
  page,
}) => {
  const line = 401;
  const text = "before\n".repeat(line - 1) + "after\n" + "last\n".repeat(400);
  await open(page, search, {
    [search]: async (route, query) => {
      expect(Object.fromEntries(query)).toEqual({ ref: "fix/http", q: "after" });
      return route.fulfill({
        json: { ...sample.search, items: [{ path: "dir #1/a+b.txt", line, text: "after" }] },
      });
    },
    [repo + "/blob"]: (route, params) => {
      expect(Object.fromEntries(params)).toEqual({ ref: "fix/http", path: "dir #1/a+b.txt" });
      return route.fulfill({ json: { ...fixtures.blob, text } });
    },
  });
  const branch = page.getByLabel("Branch", { exact: true });
  await branch.focus();
  await page.keyboard.press("End");
  await page.keyboard.press("Tab");
  await expect(page.getByLabel("Query")).toBeFocused();
  await page.keyboard.type("after");
  await page.keyboard.press("Enter");
  const hit = page.getByRole("link", { name: /a\+b.txt/ });
  await expect(hit).toHaveAttribute("href", /line=401&oid=777/);
  await expect(page).toHaveURL(route);
  await capture(page, "search");
  await hit.focus();
  await page.keyboard.press("Enter");
  await expect(page.locator("#L401")).toBeInViewport();
  await expect(page.locator("#L401")).toHaveText("after");
  await expect(page.locator("pre *")).toHaveCount(3);
  await page.goBack();
  await expect(page.getByLabel("Query")).toHaveValue("after");
  await expect(hit).toBeVisible();
  await page.goForward();
  await expect(page.locator("#L401")).toBeInViewport();
  await page.reload();
  await expect(page.locator("#L401")).toBeInViewport();
});

test("a late response never replaces a refined query, and size failures are actionable", async ({
  page,
}) => {
  let release!: () => void;
  const wait = new Promise<void>((resolve) => {
    release = resolve;
  });
  await open(page, route, {
    [search]: async (route, query) => {
      if (query.get("q") === "after") {
        await wait;
        return route.fulfill({ json: sample.search });
      }
      if (query.get("q") === "a") return route.fulfill({ status: 413, body: "large" });
      if (query.get("q") === "missing") return route.fulfill({ json: { oid: next, items: [] } });
      return route.fulfill({
        json: { oid: next, items: [{ path: "new.txt", text: "narrow", line: 9 }] },
      });
    },
  });
  const q = page.getByLabel("Query");
  await expect(page.getByText(/Searching fix/)).toBeVisible();
  await q.fill("a");
  await q.press("Enter");
  await expect(page.getByRole("alert")).toContainText("Narrow");
  await expect(page.getByText("No matches")).toHaveCount(0);
  await q.fill("narrow");
  await q.press("Enter");
  await expect(page.getByText(/new.txt/)).toBeVisible();
  release();
  await expect(page.getByText(/notes.txt/)).toHaveCount(0);
  await q.fill("missing");
  await expect(page.getByText(/new.txt/)).toHaveCount(0);
  await q.press("Enter");
  await expect(page.getByText("No matches")).toBeVisible();
  await q.fill("  ");
  await q.press("Enter");
  await expect(page.getByRole("alert")).toContainText("single line");
  await page.goBack();
  await expect(page.getByText(/new.txt/)).toBeVisible();
});

test("a moved branch never highlights the wrong line and offers an updated search", async ({
  page,
}) => {
  await open(page, file, {
    [repo + "/blob"]: (route) => route.fulfill({ json: { ...fixtures.blob, oid: next } }),
    [search]: (route) => route.fulfill({ json: { oid: next, items: [] } }),
  });
  await expect(page.getByText(/branch moved/)).toBeVisible();
  await expect(page.locator("mark")).toHaveCount(0);
  await page.getByText("Repeat search").click();
  await expect(page.getByText(/different revision/)).toBeVisible();
  await expect(page.getByText("No matches")).toBeVisible();
  await expect(page.getByLabel("Query")).toHaveValue("after");
});

for (const deleted of [true, false]) {
  test(
    "missing path checks the latest tip when the branch " + (deleted ? "disappears" : "moves"),
    async ({ page }) => {
      let checks = 0;
      await open(page, file, {
        [repo + "/branches"]: (route) =>
          route.fulfill({
            json:
              checks++ === 0
                ? fixtures.branches
                : { items: deleted ? [] : [{ name: "fix/http", oid: next }] },
          }),
        [repo + "/blob"]: (route) => failure(route, 404, "path_not_found"),
      });
      await expect(page.getByRole("alert")).toContainText(
        deleted ? "no longer exists" : "branch moved",
      );
      expect(checks).toBe(2);
      await expect(page.locator("mark")).toHaveCount(0);
      if (deleted) {
        await page.reload();
        await expect(page.getByRole("alert")).toContainText("no longer exists");
        await expect(page.getByText("This repository is empty")).toHaveCount(0);
      }
    },
  );
}
test("large and unsupported previews return to the exact result at 320px", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 710 });
  let kind = "too_large";
  await open(page, file, {
    [repo + "/blob"]: (route) =>
      route.fulfill({ json: { kind, text: null, oid: sample.search.oid } }),
  });
  for (const reason of [/512 KiB/, /cannot be previewed/]) {
    await expect(page.getByText(reason)).toBeVisible();
    await fits(page);
    await page.getByText("Back to search results").click();
    const result = page.getByRole("link", { name: /notes.txt/ });
    await expect(result).toBeFocused();
    await expect(result).toContainText("Line 2");
    await expect(result).toContainText("after");
    await expect(page.getByText("77777777")).toBeVisible();
    await capture(page, "search-phone");
    kind = "unsupported";
    await result.click();
  }
});

test("a large preview preserves the selected excerpt when a push removes the match", async ({
  page,
}) => {
  let moved = false;
  await open(page, route, {
    [search]: (request) =>
      request.fulfill({ json: moved ? { oid: next, items: [] } : sample.search }),
    [repo + "/blob"]: (request) =>
      request.fulfill({ json: { kind: "too_large", text: null, oid: sample.search.oid } }),
  });
  await page.getByRole("link", { name: /notes.txt/ }).click();
  await expect(page.getByText(/512 KiB/)).toBeVisible();
  moved = true;
  await page.getByText("Back to search results").click();
  await expect(page.getByText("No matches")).toBeVisible();
  const original = page.getByRole("region", { name: "Original match" });
  await expect(original).toContainText("notes.txt · Line 2");
  await expect(original).toContainText("after");
  await expect(original).toContainText(sample.search.oid);
  await page.setViewportSize({ width: 320, height: 710 });
  await fits(page);
  await capture(page, "original-match");
});

test("Back after a push distinguishes refreshed results from the previous revision", async ({
  page,
}) => {
  let moved = false;
  await open(page, route, {
    [search]: (route) => route.fulfill({ json: moved ? { oid: next, items: [] } : sample.search }),
    [repo + "/blob"]: (route) => {
      moved = true;
      return route.fulfill({ json: fixtures.blob });
    },
  });
  await page.getByRole("link", { name: /notes.txt/ }).click();
  await expect(page.locator("#L2")).toHaveText("after");
  await page.goBack();
  await expect(page.getByText(/different revision/)).toBeVisible();
  await expect(page.getByText("No matches")).toBeVisible();
});

test("Back remembers the first query's revision after a second search", async ({ page }) => {
  let moved = false;
  await open(page, route, {
    [search]: (request, params) => {
      if (params.get("q") === "other") {
        return request.fulfill({ json: { oid: sample.search.oid, items: [] } });
      }
      return request.fulfill({ json: moved ? { oid: next, items: [] } : sample.search });
    },
  });
  await expect(page.getByRole("link", { name: /notes.txt/ })).toBeVisible();
  const input = page.getByLabel("Query");
  await input.fill("other");
  await input.press("Enter");
  await expect(page.getByText("No matches")).toBeVisible();
  moved = true;
  await input.fill("after");
  await input.press("Enter");
  await expect(page.getByText(/different revision/)).toBeVisible();
  await page.goBack();
  await expect(input).toHaveValue("other");
  await page.goBack();
  await expect(input).toHaveValue("after");
  await expect(page.getByText("No matches")).toBeVisible();
  await expect(page.getByText(/different revision/)).toBeVisible();
});

test("a second preview does not replace an earlier selected match", async ({ page }) => {
  let moved = false;
  const first = sample.search.items[0]!;
  const items = [first, { ...first, path: "second.txt" }];
  await open(page, route, {
    [search]: (request) =>
      request.fulfill({ json: moved ? { oid: next, items: [] } : { ...sample.search, items } }),
    [repo + "/blob"]: (request) =>
      request.fulfill({ json: { kind: "too_large", text: null, oid: sample.search.oid } }),
  });
  await page.getByRole("link", { name: /notes.txt/ }).click();
  await page.getByText("Back to search results").click();
  await page.getByRole("link", { name: /second.txt/ }).click();
  await expect(page.getByText(/512 KiB/)).toBeVisible();
  await page.goBack();
  await expect(page.getByRole("link", { name: /second.txt/ })).toBeVisible();
  await page.goBack();
  await expect(page.getByText(/512 KiB/)).toBeVisible();
  moved = true;
  await page.getByText("Back to search results").click();
  await expect(page.getByRole("region", { name: "Original match" })).toContainText("notes.txt");
});

test("empty search keeps edits through a new branch and a transient error", async ({ page }) => {
  let empty = true;
  let failed = true;
  await open(page, search, {
    [repo + "/branches"]: (route) =>
      route.fulfill({ json: empty ? { items: [] } : fixtures.branches }),
    [search]: (route) =>
      failed ? failure(route, 503, "service_unavailable") : route.fulfill({ json: sample.search }),
  });
  await expect(page.getByText(/Push a branch/)).toBeVisible();
  const input = page.getByLabel("Query");
  await input.fill("after");
  empty = false;
  await page.getByText("Refresh branches").click();
  await expect(page.getByLabel("Branch", { exact: true })).toHaveValue("main");
  await expect(input).toHaveValue("after");
  await input.press("Enter");
  await expect(page.getByRole("alert")).toContainText("service_unavailable");
  await expect(input).toHaveValue("after");
  failed = false;
  await page.getByText("Retry").click();
  await expect(page.getByText(/notes.txt/)).toBeVisible();
});
