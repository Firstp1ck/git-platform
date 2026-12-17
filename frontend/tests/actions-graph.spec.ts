import { expect, test, type Page, type Route } from "@playwright/test";
import a from "../../wiki/fixtures/actions.json" with { type: "json" };
import f from "../../wiki/fixtures/responses.json" with { type: "json" };
import { failure, fits, open, repo } from "./fixtures";

const detail = repo + "/actions/runs/51";
const graph = detail + "/graph";
const button = (page: Page, name: string) => page.getByRole("button", { name, exact: true });
const disclosure = (page: Page) => button(page, "Dependency graph");
const node = (key: string, needs: string[] = [], kind = "job", parent: string | null = null) => ({
  key,
  needs,
  kind,
  parent,
});
const reply = {
  run_id: 51,
  attempt_id: 62,
  attempt_number: 2,
  nodes: [
    node("build"),
    node("deploy", ["test"], "call"),
    node("deploy/check", [], "call", "deploy"),
    node("deploy/check/lint", [], "job", "deploy/check"),
    node("deploy/publish", ["deploy/check"], "job", "deploy"),
    node("skipped"),
    node("test", ["build"]),
  ],
};
const mock = (json: unknown) => (route: Route) => route.fulfill({ json });

test("members explore direct dependencies and call membership by keyboard on demand", async ({
  page,
}) => {
  const reads: string[] = [];
  page.on("request", (request) => {
    if (request.url().includes("/actions/runs/51/") || request.method() !== "GET")
      reads.push(
        request.method() + " " + new URL(request.url()).pathname + new URL(request.url()).search,
      );
  });
  await open(page, detail, {
    [repo]: mock({ ...f.repo, role: "reader", can_push: false }),
    [detail]: mock(a.run),
    [graph]: mock(reply),
  });
  await expect(page.locator(".action-job")).toHaveCount(4);
  await expect(disclosure(page)).toHaveAttribute("aria-expanded", "false");
  expect(reads).toEqual([]);
  await disclosure(page).press("Enter");
  const region = page.getByRole("region", { name: "Dependency graph" });
  await expect(region).toContainText("Job ID 103");
  await expect(region).toContainText("Reused from job ID 101");
  await region.getByRole("button", { name: "test", exact: true }).press("Enter");
  await expect(region).toContainText('000:{"os":"linux"}');
  await expect(region).toContainText('001:{"os":"bsd"}');
  await expect(region).toContainText("Job ID 106");
  await region.getByRole("button", { name: "deploy", exact: true }).press("Enter");
  await expect(region).toContainText("Reusable call");
  await region.getByRole("button", { name: "deploy/check", exact: true }).press("Enter");
  await expect(region).toContainText("Inside call");
  await expect(region).toContainText("No prerequisites");
  await region.getByRole("button", { name: "deploy/publish", exact: true }).press("Enter");
  await expect(region).toContainText("No job rows yet");
  await button(page, "List").press("Enter");
  await region
    .getByRole("list", { name: "Prerequisites" })
    .getByRole("button", { name: "deploy/check" })
    .press("Enter");
  await expect(region.getByRole("list", { name: "Dependents" })).toContainText("deploy/publish");
  await region
    .getByRole("list", { name: "Jobs and calls" })
    .getByRole("button", { name: "Inspect skipped" })
    .press("Enter");
  await expect(region).toContainText("No dependents");
  await expect(region).toContainText("Job ID 104");
  await disclosure(page).press("Enter");
  await expect(region.getByRole("combobox")).toHaveCount(0);
  expect(reads).toEqual(["GET /api/v1" + graph]);
});

test("unavailable, missing, failed and inconsistent graphs leave independent run controls usable", async ({
  page,
}) => {
  let respond = (route: Route) => failure(route, 404, "not_found");
  const run = structuredClone(a.run);
  run.latest_attempt.jobs[2]!.reason = "environment_pending";
  await open(page, detail, {
    [detail]: mock(run),
    [detail + "/pending_deployments"]: mock({ run_id: 51, attempt: 2, items: [] }),
    [graph]: (route) => respond(route),
  });
  await disclosure(page).click();
  await expect(page.getByText(/dependency graph is unavailable/)).toBeVisible();
  const cases: [(r: Route) => Promise<void>, string][] = [
    [mock({ ...reply, nodes: null }), "No dependency graph was recorded"],
    [mock({ ...reply, attempt_id: 61 }), "does not match"],
    [mock({ ...reply, nodes: reply.nodes.slice(0, -1) }), "does not match"],
    [mock({ ...reply, contexts: { private: "internal-value" } }), "invalid dependency graph"],
    [
      (failureRoute) => failure(failureRoute, 503, "internal-value"),
      "Could not load the dependency graph",
    ],
  ];
  for (const [handler, message] of cases) {
    respond = handler;
    await button(page, "Refresh run").click();
    await expect(page.getByText(message)).toBeVisible();
    await expect(page.getByText("internal-value", { exact: false })).toHaveCount(0);
    await expect(page.locator(".action-job")).toHaveCount(4);
    await expect(button(page, "Cancel run")).toBeVisible();
    await expect(page.getByRole("link", { name: "View log for job 103" })).toBeVisible();
    await expect(page.getByText(/no pending review was listed/)).toBeVisible();
  }
  respond = mock(reply);
  await button(page, "Retry").click();
  await expect(page.getByRole("combobox", { name: "Job or call" })).toBeVisible();
});

test("a denied graph read clears private run data", async ({ page }) => {
  await open(page, detail, {
    [detail]: mock(a.run),
    [graph]: (route) => failure(route, 403, "forbidden"),
  });
  await expect(page.locator(".action-job")).toHaveCount(4);
  await disclosure(page).click();
  await expect(page.getByText(/Only repository members can view Actions runs/)).toBeVisible();
  await expect(page.locator(".action-job, #action-run-title, #action-run-history")).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText("inspect.yml");
  await expect(disclosure(page)).toHaveCount(0);
});

test("a fresh attempt discards an outstanding graph read and rechecks membership", async ({
  page,
}) => {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => (release = resolve));
  let reads = 0;
  let visitor = false;
  await open(page, detail, {
    [repo]: (route) =>
      route.fulfill({
        json: visitor
          ? {
              ...f.repo,
              role: "visitor",
              visibility: "public",
              can_collaborate: false,
              can_push: false,
              can_administer: false,
            }
          : f.repo,
      }),
    [detail]: (route) => route.fulfill({ json: reads ? a.run_reran_jobs : a.run }),
    [graph]: async (route) => {
      if (++reads === 1) {
        await gate;
        return route.fulfill({ json: reply });
      }
      await route.fulfill({ json: { ...reply, attempt_id: 63, attempt_number: 3 } });
    },
  });
  const region = page.getByRole("region", { name: "Dependency graph" });
  try {
    await disclosure(page).click();
    await expect.poll(() => reads).toBe(1);
    await expect(region).toContainText("Loading dependency graph");
    await button(page, "Refresh run").click();
    await expect(region).toContainText("Job ID 105");
    await expect(region).toContainText("attempt 3");
  } finally {
    release();
  }
  await region.getByRole("button", { name: "test", exact: true }).click();
  await expect(region).toContainText("No job rows yet");
  await expect(region).not.toContainText("linux");
  visitor = true;
  await button(page, "Refresh run").click();
  await expect(page.getByText(/Only repository members can view Actions runs/)).toBeVisible();
  await expect(region).toHaveCount(0);
  expect(reads).toBe(2);
});

test("a dynamic matrix gains rows after a same-attempt refresh", async ({ page }) => {
  const early = structuredClone(a.run);
  early.latest_attempt.jobs.splice(2);
  let expanded = false;
  await open(page, detail, {
    [detail]: (r) => r.fulfill({ json: expanded ? a.run : early }),
    [graph]: mock(reply),
  });
  await disclosure(page).click();
  const region = page.getByRole("region", { name: "Dependency graph" });
  const picker = region.getByRole("combobox", { name: "Job or call" });
  await picker.selectOption("test");
  await expect(region).toContainText("No job rows yet");
  expanded = true;
  await button(page, "Refresh run").click();
  await expect(page.locator(".action-job")).toHaveCount(4);
  await picker.selectOption("test");
  await expect(region.getByRole("list", { name: "Job rows" }).getByRole("listitem")).toHaveCount(2);
  await expect(region).toContainText("Job ID 105");
  await expect(region).toContainText("Job ID 106");
});

test("dense dependencies stay paged and long keys wrap at 320px in both themes", async ({
  page,
}) => {
  const names = Array.from(
    { length: 255 },
    (_, i) => "a" + String(i).padStart(3, "0") + "x".repeat(124),
  );
  const nodes = names.map((name, i) => node(name, names.slice(0, i)));
  nodes.push(node("z", names));
  const run = structuredClone(a.run);
  run.latest_attempt.jobs = [];
  await open(page, detail, { [detail]: mock(run), [graph]: mock({ ...reply, nodes }) });
  await disclosure(page).click();
  const region = page.getByRole("region", { name: "Dependency graph" });
  const picker = region.getByRole("combobox", { name: "Job or call" });
  await expect(picker.getByRole("option")).toHaveCount(256);
  await expect(region.getByRole("listitem")).toHaveCount(6);
  await button(page, "Next dependents").press("Enter");
  await expect(region.getByRole("list", { name: "Dependents" })).toContainText(names[7]!);
  await picker.selectOption("z");
  await button(page, "List").press("Enter");
  await expect(region.getByRole("listitem")).toHaveCount(12);
  await button(page, "Next jobs and calls").press("Enter");
  await expect(region.getByRole("list", { name: "Jobs and calls" })).toContainText(names[7]!);
  await button(page, "Next prerequisites").press("Enter");
  await region.getByRole("button", { name: names[8]!, exact: true }).press("Enter");
  await expect(picker).toBeFocused();
  await expect(picker).toHaveValue(names[8]!);
  await page.setViewportSize({ width: 320, height: 780 });
  for (const colorScheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme });
    for (const view of ["Graph", "List"]) {
      await button(page, view).click();
      await fits(page);
      await expect(region.getByRole("heading")).toHaveText(names[8]!);
      await expect(region.getByRole("listitem")).toHaveCount(view === "List" ? 18 : 12);
    }
  }
});

test("a late denial after leaving a run cannot clear a different run", async ({ page }) => {
  const list = repo + "/actions/runs";
  const other = list + "/52";
  let release!: () => void;
  const gate = new Promise<void>((resolve) => (release = resolve));
  let started = false;
  let finished!: () => void;
  const handled = new Promise<void>((resolve) => (finished = resolve));
  await open(page, detail, {
    [detail]: mock(a.run),
    [graph]: async (route) => {
      started = true;
      await gate;
      try {
        await failure(route, 403, "forbidden");
      } finally {
        finished();
      }
    },
    [list]: mock(a.runs),
    [other]: mock(a.runs.items[1]),
    [other + "/graph"]: mock({
      ...reply,
      run_id: 52,
      attempt_id: 63,
      attempt_number: 1,
      nodes: [node("build"), node("skipped", ["build"])],
    }),
  });
  try {
    await disclosure(page).click();
    await expect.poll(() => started).toBe(true);
    await page.getByRole("link", { name: "Back to Actions runs" }).click();
    await page.getByRole("link", { name: "Run #2" }).click();
    await expect(disclosure(page)).toHaveAttribute("aria-expanded", "false");
    await disclosure(page).click();
    await expect(page.getByRole("list", { name: "Dependents" })).toContainText("skipped");
  } finally {
    release();
  }
  await handled;
  await button(page, "skipped").press("Enter");
  await expect(page.getByRole("list", { name: "Prerequisites" })).toContainText("build");
  await expect(page.getByRole("heading", { name: "Run #2" })).toBeVisible();
});

test("an account change drops the open graph before the next member inspects the run", async ({
  page,
}) => {
  let switched = false;
  let reads = 0;
  await open(page, detail, {
    "/session": (route) =>
      route.fulfill({ json: switched ? { ...f.session, user: "alex" } : f.session }),
    [detail]: mock(a.run),
    [graph]: (route) => {
      reads++;
      return route.fulfill({ json: switched ? { ...reply, nodes: null } : reply });
    },
  });
  await disclosure(page).click();
  const picker = page.getByRole("combobox", { name: "Job or call" });
  await picker.selectOption("deploy/check/lint");
  await expect(page.getByRole("heading", { name: "deploy/check/lint" })).toBeVisible();
  switched = true;
  await page.evaluate(() => new BroadcastChannel("git-platform-session").postMessage("changed"));
  await expect(disclosure(page)).toHaveAttribute("aria-expanded", "false");
  await expect(page.locator("body")).not.toContainText("deploy/check/lint");
  expect(reads).toBe(1);
  await disclosure(page).click();
  await expect(page.getByText(/No dependency graph was recorded/)).toBeVisible();
  expect(reads).toBe(2);
});
