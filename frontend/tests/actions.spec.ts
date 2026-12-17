import { expect, test, type Page, type Route } from "@playwright/test";
import a from "../../wiki/fixtures/actions.json" with { type: "json" };
import s from "../../wiki/fixtures/runs.json" with { type: "json" };
import f from "../../wiki/fixtures/responses.json" with { type: "json" };
import identity from "../../wiki/fixtures/identity.json" with { type: "json" };
import { open, repo, capture, fits, failure } from "./fixtures";

const api = repo + "/actions";
const page14 = repo + "/actions/14";
const mock = (json: unknown) => (r: Route) => r.fulfill({ json });
const link = (p: Page, name: string) => p.getByRole("link", { name, exact: true });
const button = (p: Page, name: string) => p.getByRole("button", { name, exact: true });
const small = { width: 320, height: 780 };
const [latest, first] = a.history.items as [typeof a.policy, typeof a.policy];
const disabled = a.disabled;
const newest = { items: [disabled, latest], next: latest.id };
const older = { items: [first], next: null };
const visitor = {
  ...f.repo,
  visibility: "public",
  role: "visitor",
  can_push: false,
  can_administer: false,
  can_collaborate: false,
};
const automation = {
  [repo + "/automation/workflows"]: mock(s.workflows),
  [repo + "/automation/runs"]: mock({ items: [], next: null }),
};

/** Actions handlers that record each policy read, keyed by API path plus query. */
function policyRoutes(reads: string[], overrides: Record<string, (r: Route) => unknown> = {}) {
  const record = (path: string, json: () => unknown) => (r: Route, q: URLSearchParams) => {
    const key = path + (q.size ? "?" + q : "");
    reads.push(key);
    const override = overrides[key];
    if (override) return override(r) as Promise<void>;
    return r.fulfill({ json: json() });
  };
  return {
    [api]: record(api, () => ({ items: [disabled] })),
    [api + "/14"]: record(api + "/14", () => disabled),
    [api + "/9"]: record(api + "/9", () => first),
    [api + "/14/history"]: record(api + "/14/history", () => newest),
    [api + "/9/history"]: record(api + "/9/history", () => newest),
  };
}

test("members browse policies from More, page history, open a revision and return with Back", async ({
  page,
}) => {
  const reads: string[] = [];
  const routes = policyRoutes(reads);
  await open(page, repo, {
    ...routes,
    [api + "/14/history"]: (r, q) => {
      reads.push(api + "/14/history" + (q.size ? "?" + q : ""));
      return r.fulfill({ json: q.get("before") === "12" ? older : newest });
    },
    [api + "/9/history"]: (r, q) => {
      reads.push(api + "/9/history" + (q.size ? "?" + q : ""));
      return r.fulfill({ json: q.get("before") === "12" ? older : newest });
    },
  });
  // Below the desktop breakpoint, the workspace destinations collapse into More.
  await page.setViewportSize(small);
  const more = page.getByRole("button", { name: "More" });
  await expect(more).toBeVisible();
  expect(reads).toEqual([]);
  await more.press("Enter");
  await link(page, "Actions").press("Enter");
  await expect(page).toHaveURL(/\/repos\/7\/actions$/);
  await expect(more).toHaveAccessibleName("Actions, More");
  await page.setViewportSize({ width: 1280, height: 820 });
  await expect(link(page, "Actions")).toHaveAttribute("aria-current", "page");
  const row = page.getByRole("article");
  await expect(row).toContainText("Disabled");
  await expect(row).toContainText("Version 4 · Policy #14");
  await expect(row).toContainText("Triggers push, workflow_dispatch");
  await expect(row.getByLabel("Commit " + disabled.source_commit)).toHaveText(
    disabled.source_commit.slice(0, 12),
  );
  await expect(page.getByText(/does not show whether a runner is available/)).toBeVisible();
  await capture(page, "actions-list");
  await link(page, disabled.path).press("Enter");
  await expect(page).toHaveURL(page14);
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(disabled.path);
  await expect(page.getByText(/Disabled by/)).toBeVisible();
  await expect(page.getByText(disabled.approval_fingerprint)).toBeVisible();
  await expect(page.getByText(disabled.files[0]!.tree_oid!)).toBeVisible();
  await expect(page.getByText(disabled.files[0]!.content_tree_sha256!)).toBeVisible();
  await expect(page.getByText("Content digest not recorded.")).toHaveCount(2);
  await expect(page.getByText("ubuntu-latest")).toBeVisible();
  await expect(page.locator("dd").filter({ hasText: "contents" })).toContainText("read");
  await expect(page.locator("[aria-current=page]").filter({ hasText: "Policy #14" })).toBeVisible();
  await expect(page.getByRole("button", { name: /approve|disable|dispatch/i })).toHaveCount(0);
  await capture(page, "actions-revision");
  await link(page, "Older").press("Enter");
  await expect(page).toHaveURL(page14 + "?before=12");
  await link(page, "Version 1 · Policy #9").press("Enter");
  await expect(page).toHaveURL(repo + "/actions/9?before=12");
  await expect(page.getByText(/Approved by/)).toBeVisible();
  await expect(page.getByText(first.approval_fingerprint)).toBeVisible();
  await expect(page.locator("[aria-current=page]").filter({ hasText: "Policy #9" })).toBeVisible();
  await page.goBack();
  await expect(page).toHaveURL(page14 + "?before=12");
  await expect(link(page, "Version 1 · Policy #9")).toBeVisible();
  await expect(page.getByText(disabled.approval_fingerprint)).toBeVisible();
  await page.goForward();
  await expect(page.getByText(first.approval_fingerprint)).toBeVisible();
  await page.reload();
  await expect(page.getByText(first.approval_fingerprint)).toBeVisible();
  await link(page, "Newest").click();
  await expect(page).toHaveURL(repo + "/actions/9");
  await link(page, "Back to Actions").click();
  await expect(page.getByRole("article")).toHaveCount(1);
  expect(reads.every((path) => path.startsWith(api))).toBe(true);
  expect(reads).toContain(api + "/14/history?before=12");
  expect(reads).toContain(api + "/9/history?before=12");
});

test("long paths and digests fit at 320px in light and dark themes", async ({ page }) => {
  const long = ".github/workflows/" + "release-and-deploy-".repeat(8) + "final.yml";
  const pins = [
    ...disabled.pins,
    {
      call_path: "remote:" + "owner/" + "x".repeat(120) + "@v1",
      kind: "remote_action",
      requested_ref: "owner/" + "x".repeat(120) + "@v1",
      resolved_ref: "a".repeat(40),
      content_sha256: "b".repeat(64),
      source_authority: "reviewed_pin",
    },
  ];
  const item = { ...disabled, path: long, enabled: true, pins };
  await open(page, page14, {
    [api]: mock({ items: [item] }),
    [api + "/14"]: mock(item),
    [api + "/14/history"]: mock({ items: [item], next: null }),
  });
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(long);
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.setViewportSize(small);
    await fits(page);
    await capture(page, "actions-revision-phone-" + scheme);
    await link(page, "Back to Actions").click();
    await expect(link(page, long)).toBeVisible();
    await fits(page);
    await capture(page, "actions-list-phone-" + scheme);
    await page.goBack();
    await expect(page.getByRole("heading", { level: 1 })).toHaveText(long);
    await page.setViewportSize({ width: 1280, height: 820 });
    await fits(page);
  }
});

test("empty, failed, malformed and older-server lists never look like each other", async ({
  page,
}) => {
  let reply: (r: Route) => unknown = mock(a.policies_empty);
  await open(page, api, { [api]: (r) => reply(r) as Promise<void> });
  await expect(page.getByText("No Actions policies approved yet.")).toBeVisible();
  reply = (r) => failure(r, 503, "service_unavailable");
  await button(page, "Refresh policies").click();
  await expect(page.getByRole("alert")).toContainText("Rejected service_unavailable");
  await expect(page.getByText("No Actions policies approved yet.")).toHaveCount(0);
  reply = mock({ items: [{ ...a.policies.items[0], executable: true }] });
  await button(page, "Retry").click();
  await expect(page.getByRole("alert")).toContainText("unexpected response");
  await expect(page.getByRole("article")).toHaveCount(0);
  reply = (r) => failure(r, 404, "not_found");
  await button(page, "Retry").click();
  await expect(page.getByText(/unavailable on this server/)).toBeVisible();
  await expect(page.getByText("No Actions policies approved yet.")).toHaveCount(0);
  reply = mock(a.policies);
  await button(page, "Refresh policies").click();
  await expect(page.getByRole("article")).toContainText("Approved");
  await expect(page.getByRole("article")).toContainText("Version 2 · Policy #12");
});

test("a mismatched revision, inconsistent history and a late reply are not shown", async ({
  page,
}) => {
  let release!: () => void;
  const late = new Promise<void>((r) => (release = r));
  await open(page, page14, {
    [api + "/14"]: mock(latest),
    [api + "/14/history"]: mock(newest),
    [api + "/12"]: async (r) => {
      await late;
      await r.fulfill({ json: latest }).catch(() => {});
    },
    [api + "/12/history"]: mock(newest),
    [api + "/9"]: mock(first),
    [api + "/9/history"]: mock({ items: [latest, disabled], next: null }),
  });
  await expect(page.getByText(/returned a different revision/)).toBeVisible();
  await expect(page.getByText(latest.approval_fingerprint)).toHaveCount(0);
  await page.goto(repo + "/actions/12");
  await expect(page.getByText("Loading revision…")).toBeVisible();
  await page.goto(repo + "/actions/9");
  release();
  await expect(page.getByText(first.approval_fingerprint)).toBeVisible();
  await expect(page.getByText(/inconsistent history/)).toBeVisible();
  await expect(link(page, "Version 2 · Policy #12")).toHaveCount(0);
  await expect(page.getByText(latest.approval_fingerprint)).toHaveCount(0);
});

test("a missing revision retries into the recovered policy and invalid IDs request nothing", async ({
  page,
}) => {
  const reads: string[] = [];
  let missing = true;
  await open(page, repo + "/actions/0", {
    ...policyRoutes(reads, {
      [api + "/14"]: (r) =>
        missing ? failure(r, 503, "service_unavailable") : r.fulfill({ json: disabled }),
    }),
  });
  await expect(page.getByRole("heading", { name: "Page not found" })).toBeVisible();
  await page.goto(repo + "/actions/x");
  await expect(page.getByRole("heading", { name: "Page not found" })).toBeVisible();
  expect(reads).toEqual([]);
  await page.goto(page14);
  await expect(page.getByRole("alert").first()).toContainText("Rejected service_unavailable");
  missing = false;
  await button(page, "Retry").click();
  await expect(page.getByText(disabled.approval_fingerprint)).toBeVisible();
});

test("guests and signed-in visitors never request policies and see no Actions entry", async ({
  page,
}) => {
  let signedIn = false;
  let reads = 0;
  const privateRead = (r: Route) => {
    reads++;
    return failure(r, 403, "forbidden");
  };
  await open(page, repo, {
    "/session": (r) => r.fulfill({ json: signedIn ? f.session : f.logout }),
    [repo]: mock(visitor),
    [api]: privateRead,
    [api + "/14"]: privateRead,
    [api + "/14/history"]: privateRead,
  });
  for (const signed of [false, true]) {
    signedIn = signed;
    for (const path of [api, page14 + "?before=12"]) {
      await page.goto(path);
      await expect(
        page.getByText("Only repository members can view Actions policies."),
      ).toBeVisible();
    }
    await expect(link(page, "Actions")).toHaveCount(0);
  }
  expect(reads).toBe(0);
});

test("losing membership removes policy data before the slow access refresh finishes", async ({
  page,
}) => {
  let denied = false;
  let resume!: () => void;
  const gate = new Promise<void>((r) => (resume = r));
  await open(page, page14, {
    [repo]: async (r) => {
      if (denied) await gate;
      await r.fulfill({
        json: denied
          ? visitor
          : {
              ...f.repo,
              role: "reader",
              can_push: false,
              can_administer: false,
            },
      });
    },
    [api + "/14"]: (r) => (denied ? failure(r, 403, "forbidden") : r.fulfill({ json: disabled })),
    [api + "/14/history"]: (r) =>
      denied ? failure(r, 403, "forbidden") : r.fulfill({ json: newest }),
  });
  await expect(page.getByText(disabled.approval_fingerprint)).toBeVisible();
  denied = true;
  try {
    await button(page, "Refresh revision").click();
    await expect(page.locator("body")).not.toContainText(disabled.approval_fingerprint);
  } finally {
    resume();
  }
  await expect(page.getByText("Only repository members can view Actions policies.")).toBeVisible();
  await expect(page.locator("body")).not.toContainText(disabled.path);
});

test("Runs and Automation settings link to Actions without requesting policies", async ({
  page,
}) => {
  const reads: string[] = [];
  await open(page, repo + "/runs", {
    ...automation,
    ...policyRoutes(reads),
    [repo + "/access"]: mock(identity.access),
    [repo + "/audit"]: mock(identity.audit),
    [repo + "/automation/requirements"]: mock(s.requirements),
  });
  await expect(page.getByRole("heading", { name: "Runs" })).toBeVisible();
  await expect(page.getByText("No runs yet.")).toBeVisible();
  expect(reads).toEqual([]);
  await link(page, "Actions policies").click();
  await expect(page.getByRole("article")).toContainText("Policy #14");
  await page.goto(repo + "/settings?tab=automation");
  await expect(page.getByRole("heading", { name: "Automation" })).toBeVisible();
  const count = reads.length;
  await link(page, "View Actions policies").click();
  await expect(page).toHaveURL(api);
  await expect(page.getByRole("article")).toContainText("Policy #14");
  expect(reads.length).toBe(count + 1);
});

test("an older server without Actions keeps Runs usable", async ({ page }) => {
  await open(page, repo + "/runs", {
    ...automation,
    [api]: (r) => failure(r, 404, "not_found"),
  });
  await expect(page.getByText("No runs yet.")).toBeVisible();
  await link(page, "Actions policies").click();
  await expect(page.getByText(/unavailable on this server/)).toBeVisible();
  // "Actions runs" sits beside it; the native Runs link keeps its exact name.
  await page.locator(".action-policies").getByRole("link", { name: "Runs", exact: true }).click();
  await expect(page.getByText("No runs yet.")).toBeVisible();
});

test("a failed permission refresh hides the revision and sends no policy reads until it recovers", async ({
  page,
}) => {
  const reads: string[] = [];
  let offline = false;
  await open(page, page14, {
    ...policyRoutes(reads),
    [repo]: (r) => (offline ? failure(r, 503, "service_unavailable") : r.fulfill({ json: f.repo })),
  });
  await expect(page.getByText(disabled.approval_fingerprint)).toBeVisible();
  offline = true;
  const count = reads.length;
  await button(page, "Refresh revision").click();
  await expect(page.getByText("Could not refresh permissions.")).toBeVisible();
  await expect(page.locator("body")).not.toContainText(disabled.approval_fingerprint);
  expect(reads.length).toBe(count);
  offline = false;
  await page
    .getByRole("alert")
    .filter({ hasText: "Could not refresh" })
    .getByRole("button", { name: "Retry" })
    .click();
  await expect(page.getByText(disabled.approval_fingerprint)).toBeVisible();
  expect(reads.length).toBe(count + 2);
});
