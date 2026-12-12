import { expect, test } from "@playwright/test";
import d from "../../docs/fixtures/discovery.json" with { type: "json" };
import fixtures from "../../docs/fixtures/responses.json" with { type: "json" };
import { open, capture, failure, fits } from "./fixtures";
const path = "/search/code";
const first = d.symbols.items[0]!;
const root = "/repos/8";

test("regex preserves empty hits, coverage and server cursor through Code and Back", async ({
  page,
}) => {
  const requests: string[] = [];
  const firstRow = d.regex_page.items[0]!;
  await open(page, path, {
    "/session": (r) => r.fulfill({ json: fixtures.logout }),
    [path]: (r, q) => {
      requests.push(q.toString());
      return r.fulfill({ json: q.has("before") ? d.regex_tail : d.regex_page });
    },
    "/repos/13": (r) => r.fulfill({ json: firstRow.repo }),
    "/repos/13/social": (r) => r.fulfill({ json: d.guest_social }),
    "/repos/13/branches": (r) => r.fulfill({ json: fixtures.branches }),
    "/repos/13/blob": (r) =>
      r.fulfill({ json: { kind: "text", oid: firstRow.oid, text: "one\ntwo\n\n" } }),
  });
  await page.getByLabel("Mode").selectOption("regex");
  await page.getByLabel("Query").fill("^$");
  await page.getByRole("button", { name: "Search" }).click();
  await expect(page.locator("summary strong")).toHaveText([
    "lab/repo-13",
    "lab/repo-11",
    "lab/repo-9",
    "lab/repo-12",
    "lab/repo-10",
  ]);
  for (const label of ["Empty repository", "Scan unavailable", "Unsupported paths", "No matches"])
    await expect(page.locator("summary").filter({ hasText: label })).toBeVisible();
  await capture(page, "regex");
  await page.getByText("Empty line").click();
  await expect(page.locator("#L3")).toBeVisible();
  await page.getByText("Back to search results").click();
  await expect(page.getByRole("link", { name: /Empty line/ })).toBeFocused();
  await page.getByText("Older").click();
  await expect(page.getByText(/Too large to show/)).toBeVisible();
  expect(requests).toEqual([
    "q=%5E%24&mode=regex",
    "q=%5E%24&mode=regex",
    "q=%5E%24&mode=regex&before=9",
  ]);
  await page.getByLabel("Query").fill("another");
  await page.getByLabel("Query").press("Enter");
  await expect(page).toHaveURL(path + "?q=another&mode=regex");
  await page.goBack();
  await expect(page.getByLabel("Query")).toHaveValue("^$");
  await expect(page.getByText(/Too large to show/)).toBeVisible();
});

test("symbol definitions survive a push, implicit scope, refresh and changed visibility", async ({
  page,
}) => {
  let changed = false,
    revoked = false;
  const requests: string[] = [];
  await page.setViewportSize({ width: 375, height: 790 });
  await open(page, path + "?q=retry_delay&mode=symbol&repo=8&definitions=1", {
    [root]: (r) => r.fulfill({ json: first.repo }),
    [root + "/social"]: (r) => r.fulfill({ json: d.social }),
    [root + "/branches"]: (r) => r.fulfill({ json: fixtures.branches }),
    [root + "/blob"]: (r) => {
      changed = true;
      return r.fulfill({ json: { kind: "text", oid: "a".repeat(40), text: "new\n".repeat(12) } });
    },
    [path]: (r, q) => {
      requests.push(q.toString());
      if (revoked) return failure(r, 404, "repository_not_found");
      return r.fulfill({
        json: {
          items: [changed ? { ...first, oid: "a".repeat(40), items: first.items.slice(1) } : first],
          next: null,
        },
      });
    },
  });
  const hit = page.getByRole("link", { name: /Line 8/ });
  await expect(hit).toBeVisible();
  await expect(page.getByText(/pause =/)).toHaveCount(0);
  await capture(page, "symbol-phone");
  await hit.click();
  const params = new URL(page.url()).searchParams;
  expect(params.has("scopeRef")).toBe(false);
  expect(params.get("scopeRepo")).toBe("8");
  expect(params.get("origin")).toBe("code");
  expect(params.get("oid")).toBe(first.oid);
  await expect(page.getByText(/The branch moved/)).toBeVisible();
  await expect(page.locator("mark")).toHaveCount(0);
  await page.getByText("Repeat search").click();
  await expect(page.getByText("No likely definitions")).toBeVisible();
  await expect(page.getByLabel("Likely definitions only")).toBeChecked();
  expect(requests).toEqual([
    "q=retry_delay&mode=symbol&repo=8",
    "q=retry_delay&mode=symbol&repo=8",
  ]);
  revoked = true;
  await page.getByRole("button", { name: "Search" }).click();
  await expect(page.getByText("Repository unavailable")).toBeVisible();
  await expect(page.getByText(/lab\/example/)).toHaveCount(0);
  await fits(page);
});

test("superseded searches cannot display old code, errors discard results and do not retry overflow", async ({
  page,
}) => {
  let release!: () => void;
  let waiting = false;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  const calls: string[] = [];
  await open(page, path + "?q=old&mode=literal", {
    [path]: async (r, q) => {
      const term = q.get("q")!;
      calls.push(term);
      if (term === "old") {
        waiting = true;
        await gate;
        return r.fulfill({ json: d.symbols });
      }
      if (term === "large") return failure(r, 413, "limit_exceeded");
      if (term === "invalid") return failure(r, 400, "invalid_input");
      if (term === "changed") return r.fulfill({ status: 503, json: d.search_changed });
      return r.fulfill({ json: { items: [], next: null } });
    },
  });
  const query = page.getByLabel("Query");
  async function search(term: string) {
    await query.fill(term);
    await query.press("Enter");
  }
  try {
    await expect.poll(() => waiting).toBe(true);
    await search("current");
    await expect(page.getByText(/No readable repositories/)).toBeVisible();
  } finally {
    release();
  }
  await expect(page.getByText(/retry_delay/)).toHaveCount(0);
  await search("changed");
  await expect(page.getByRole("alert")).toContainText("visibility changed");
  await search("invalid");
  await expect(page.getByRole("alert")).toContainText("invalid_input");
  await search("large");
  await expect(page.getByRole("alert")).toContainText("Narrow the query");
  await expect(page.getByRole("button", { name: "Retry" })).toHaveCount(0);
  expect(calls).toEqual(["old", "current", "changed", "invalid", "large"]);
  expect(await page.evaluate(() => [localStorage.length, sessionStorage.length])).toEqual([0, 0]);
});

test("guest alias and scoped search denials return to their original route via sign-in", async ({
  page,
}) => {
  await open(page, "/r/lab/hidden", {
    "/session": (r) => r.fulfill({ json: fixtures.logout }),
    "/resolve/lab/hidden": (r) => failure(r, 401, "auth_required"),
    [path]: (r) => failure(r, 401, "auth_required"),
  });
  await expect(page).toHaveURL("/login?next=%2Fr%2Flab%2Fhidden");
  const next = path + "?q=x&mode=literal&repo=8";
  await page.goto(next);
  await expect(page).toHaveURL("/login?next=" + encodeURIComponent(next));
});
