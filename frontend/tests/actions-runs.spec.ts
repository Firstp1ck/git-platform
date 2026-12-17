import { expect, test, type Page, type Route } from "@playwright/test";
import a from "../../wiki/fixtures/actions.json" with { type: "json" };
import s from "../../wiki/fixtures/runs.json" with { type: "json" };
import f from "../../wiki/fixtures/responses.json" with { type: "json" };
import { open, repo, capture, fits, failure } from "./fixtures";

const api = repo + "/actions/runs";
const list = repo + "/actions/runs";
const small = { width: 320, height: 780 };
const mock = (json: unknown) => (r: Route) => r.fulfill({ json });
const link = (p: Page, name: string) => p.getByRole("link", { name, exact: true });
const button = (p: Page, name: string) => p.getByRole("button", { name, exact: true });
const [rejected, queued, rerun] = a.runs.items;
const firstPage = { items: [rejected, queued], next: queued!.id };
const olderPage = { items: [rerun], next: null };
const visitor = {
  ...f.repo,
  visibility: "public",
  role: "visitor",
  can_push: false,
  can_administer: false,
  can_collaborate: false,
};
const secrets = ["step-output-value-3b9e", "ping", "refs/heads/main"];

/** A run whose matrix cell `test (linux)` waits for an environment review. */
function waiting() {
  const data = structuredClone(a.run);
  data.latest_attempt.jobs[2]!.reason = "environment_pending";
  return data;
}
const review = {
  id: 5,
  environment: "production",
  job_id: "test",
  job_name: "test (linux)",
  matrix_key: '000:{"os":"linux"}',
  wait_timer_ends_at: "2026-12-17T12:00:00.125Z",
  expires_at: "2027-01-16T11:00:00.125Z",
  current_user_can_approve: false,
};

/** Handlers that record every Actions run read, keyed by API path plus query. */
function runRoutes(
  reads: string[],
  replies: Record<string, (r: Route, q: URLSearchParams) => unknown> = {},
) {
  const record =
    (path: string, json: (q: URLSearchParams) => unknown) => (r: Route, q: URLSearchParams) => {
      reads.push(path + (q.size ? "?" + q : ""));
      const reply = replies[path];
      if (reply) return reply(r, q) as Promise<void>;
      return r.fulfill({ json: json(q) });
    };
  return {
    [api]: record(api, (q) => (q.get("before") === String(queued!.id) ? olderPage : firstPage)),
    [api + "/51"]: record(api + "/51", () => a.run),
    [api + "/52"]: record(api + "/52", () => queued),
    [api + "/53"]: record(api + "/53", () => rejected),
    [api + "/51/pending_deployments"]: record(api + "/51/pending_deployments", () => ({
      run_id: 51,
      attempt: 2,
      items: [review],
    })),
  };
}

test("members page Actions runs from Actions, open a run with the cursor and return with Back", async ({
  page,
}) => {
  const reads: string[] = [];
  await open(page, repo + "/actions", {
    [repo + "/actions"]: mock(a.policies),
    ...runRoutes(reads),
  });
  const heading = page.locator(".action-policies .heading");
  await expect(heading.getByRole("link", { name: "Runs", exact: true })).toHaveAttribute(
    "href",
    repo + "/runs",
  );
  expect(reads).toEqual([]);
  await link(page, "Actions runs").focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(list);
  await expect(page.getByRole("heading", { name: "Actions runs" })).toBeVisible();
  const rows = page.locator(".action-run-rows > li");
  await expect(rows).toHaveCount(2);
  await expect(rows.nth(0)).toContainText("rejected");
  await expect(rows.nth(0)).toContainText("approval fingerprint mismatch");
  await expect(rows.nth(0)).toContainText("repository_dispatch · automatic · by lab");
  await expect(rows.nth(1)).toContainText("Run #2");
  await expect(rows.nth(1)).toContainText("2 jobs");
  await expect(link(page, "Run #3")).toHaveAccessibleDescription(rejected!.path);
  await capture(page, "actions-runs-list");

  await link(page, "Older").click();
  await expect(page).toHaveURL(list + "?before=52");
  await expect(rows).toHaveCount(1);
  await expect(rows.first()).toContainText("requested by alex · attempt by lab");
  await expect(link(page, "Run #1")).toHaveAttribute("href", list + "/51?before=52");
  await link(page, "Run #1").click();
  await expect(page.getByRole("heading", { name: "Run #1" })).toBeVisible();
  await expect(link(page, "Back to Actions runs")).toHaveAttribute("href", list + "?before=52");
  await page.goBack();
  await expect(page).toHaveURL(list + "?before=52");
  await expect(rows).toHaveCount(1);
  await page.goForward();
  await expect(page.getByRole("heading", { name: "Run #1" })).toBeVisible();
  await link(page, "Back to Actions runs").click();
  await link(page, "Newest").click();
  await expect(rows).toHaveCount(2);
  // A refresh rereads the same cursor once access is confirmed again.
  await page.goto(list + "?before=52");
  await expect(rows).toHaveCount(1);
  // Only the member list and detail endpoints were read; no review list without a wait.
  expect(new Set(reads)).toEqual(new Set([api, api + "?before=52", api + "/51"]));
});

test("a run shows its history, latest jobs, reused rows, steps and no input or output values", async ({
  page,
}) => {
  const reads: string[] = [];
  await open(page, list + "/51", runRoutes(reads));
  const summary = page.locator("section").filter({ has: page.locator("#action-run-title") });
  await expect(summary).toContainText("waiting");
  await expect(summary).toContainText("Reason · waiting for jobs");
  await expect(summary).toContainText(".github/workflows/inspect.yml");
  await expect(summary).toContainText("workflow_dispatch · manual");
  await expect(summary).toContainText("5".repeat(40));
  await expect(summary).toContainText("Attempt 2 of 2 · admission 10");
  await expect(summary.getByText("Requested by").locator("+ dd")).toHaveText("alex");
  await expect(summary.getByText("Latest attempt by").locator("+ dd")).toHaveText("lab");
  await expect(link(page, "Version 1 · Policy #20")).toHaveAttribute("href", repo + "/actions/20");
  await expect(summary).toContainText("None");

  const jobs = page.locator(".action-job");
  await expect(jobs).toHaveCount(4);
  await expect(page.getByRole("heading", { name: "Jobs · attempt 2" })).toBeVisible();
  await expect(page.getByText(/does not show dependencies/)).toBeVisible();
  const build = jobs.nth(0);
  await expect(build).toContainText("Reused");
  await expect(build).toContainText("Kept from job ID 101 of an earlier attempt");
  await expect(build).toContainText("Verified · claim 1");
  await expect(build).toContainText("0 ms");
  await expect(build).toContainText("Available until");
  await expect(jobs.nth(1)).toContainText("condition false");
  await expect(jobs.nth(1)).not.toContainText("Cleanup");
  await expect(jobs.nth(2)).toContainText('000:{"os":"linux"}');
  await expect(jobs.nth(2)).toContainText("waiting · queued");
  await expect(jobs.nth(2)).toContainText("Not started");
  await expect(jobs.nth(2)).toContainText("Not published");

  const steps = build.locator("summary");
  await expect(steps).toHaveText("Steps · 2 for build");
  await expect(build.locator(".action-step").first()).toBeHidden();
  await steps.focus();
  await page.keyboard.press("Enter");
  await expect(build.locator(".action-step")).toHaveCount(2);
  await expect(build.locator(".action-step").first()).toContainText("Greet");
  await expect(build.locator(".action-step").first()).toContainText("main 1 · success · exit 0");
  await expect(build.locator(".action-step").first()).toContainText("1 output");
  await expect(build.locator(".action-step").nth(1)).toContainText("Never");

  const history = page.getByRole("list", { name: "Attempt history" });
  await expect(history.getByRole("listitem")).toHaveCount(2);
  await expect(history.getByRole("listitem").nth(0)).toContainText("Attempt 2 (latest)");
  await expect(history.getByRole("listitem").nth(1)).toContainText("failed");
  await expect(history.getByRole("listitem").nth(1)).toContainText("step failed");
  for (const value of secrets) await expect(page.locator("body")).not.toContainText(value);
  await capture(page, "actions-runs-detail");
  expect(reads).toEqual([api + "/51"]);
  const stored = await page.evaluate(() => JSON.stringify({ ...localStorage, ...sessionStorage }));
  for (const value of secrets) expect(stored).not.toContain(value);
});

test("cancelling and rejected runs explain their state", async ({ page }) => {
  await open(page, list + "/51", {
    ...runRoutes([]),
    [api + "/51"]: mock(a.run_cancelling),
  });
  await expect(page.getByText("Cancellation was requested.")).toBeVisible();
  await expect(page.locator(".action-job").first()).toContainText("cancellation requested");
  await expect(page.locator(".action-job").first()).toContainText("Not verified · claim 1");
  await page.goto(list + "/53");
  await expect(page.getByText("The server did not admit this run")).toBeVisible();
  await expect(page.getByText("Policy").locator("+ dd")).toHaveText("None recorded");
  await expect(page.getByText("No jobs recorded for this attempt.")).toBeVisible();
});

test("a denied pending review read clears the private run and its jobs", async ({ page }) => {
  const reads: string[] = [];
  let refuse!: () => void;
  const pending = new Promise<void>((resolve) => (refuse = resolve));
  await open(
    page,
    list + "/51",
    runRoutes(reads, {
      [api + "/51"]: mock(waiting()),
      [api + "/51/pending_deployments"]: async (route) => {
        await pending;
        await failure(route, 403, "forbidden");
      },
    }),
  );
  try {
    await expect(page.getByText("Checking pending reviews")).toBeVisible();
    await expect(page.locator(".action-job")).toHaveCount(4);
    await expect(page.locator("body")).toContainText("inspect.yml");
  } finally {
    refuse();
  }
  await expect(page.getByText("Only repository members can view Actions runs.")).toBeVisible();
  await expect(page.locator("body")).not.toContainText("inspect.yml");
  await expect(page.locator(".action-job, #action-run-title, #action-run-history")).toHaveCount(0);
  expect(reads).toEqual([api + "/51", api + "/51/pending_deployments"]);
});

test("an environment wait shows only a review for the same run and attempt", async ({ page }) => {
  const reads: string[] = [];
  let reply: (r: Route) => Promise<void> = (r) =>
    r.fulfill({ json: { run_id: 51, attempt: 2, items: [review] } });
  await open(
    page,
    list + "/51",
    runRoutes(reads, {
      [api + "/51"]: mock(waiting()),
      [api + "/51/pending_deployments"]: (r) => reply(r),
    }),
  );
  const cell = page.locator(".action-job").nth(2);
  const reviews = page.getByRole("list", { name: "Pending reviews for test (linux)" });
  await expect(reviews).toContainText("Waiting for review in production");
  await expect(reviews).toContainText("Wait timer ends");
  await expect(reviews).toContainText("Your account cannot decide this request.");
  await expect(page.locator(".action-job").nth(3)).not.toContainText("review");
  await expect(cell.getByRole("button")).toHaveCount(0);
  await capture(page, "actions-runs-review");
  expect(reads).toEqual([api + "/51", api + "/51/pending_deployments"]);

  const cases: [(r: Route) => Promise<void>, string][] = [
    [
      (r) => r.fulfill({ json: { run_id: 51, attempt: 1, items: [review] } }),
      "belongs to another attempt",
    ],
    [(r) => r.fulfill({ json: { run_id: 51, attempt: 2, items: [] } }), "no pending review"],
    [(r) => failure(r, 404, "not_found"), "Pending reviews are unavailable."],
    [(r) => failure(r, 503, "service_unavailable"), "Could not load pending reviews."],
    [(r) => r.fulfill({ json: { run_id: 51, attempt: 2 } }), "Could not load pending reviews."],
  ];
  for (const [next, message] of cases) {
    reply = next;
    await button(page, "Refresh run").click();
    await expect(cell).toContainText(message);
    await expect(cell).toContainText("This does not mean the job was approved.");
    await expect(reviews).toHaveCount(0);
    // The run itself stays readable.
    await expect(page.getByRole("heading", { name: "Run #1" })).toBeVisible();
    await expect(page.locator(".action-job")).toHaveCount(4);
  }
  // A manual retry reads again; nothing retries on its own.
  const count = reads.length;
  await page.waitForTimeout(300);
  expect(reads.length).toBe(count);
  reply = (r) => r.fulfill({ json: { run_id: 51, attempt: 2, items: [review] } });
  await cell.getByRole("button", { name: "Retry" }).click();
  await expect(reviews).toContainText("production");
  // Retry confirms access first, which rereads the run once alongside its reviews.
  expect(reads.slice(count).sort()).toEqual([api + "/51", api + "/51/pending_deployments"]);
});

test("malformed, mismatched, empty and older-server replies are told apart", async ({ page }) => {
  let listReply: (r: Route) => Promise<void> = (r) => r.fulfill({ json: a.runs_empty });
  let detailReply: (r: Route) => Promise<void> = (r) => r.fulfill({ json: a.run });
  await open(page, list, {
    [api]: (r) => listReply(r),
    [api + "/51"]: (r) => detailReply(r),
  });
  await expect(page.getByText("No Actions runs recorded yet.")).toBeVisible();
  await page.goto(list + "?before=9");
  await expect(page.getByText("No older Actions runs.")).toBeVisible();

  listReply = (r) => r.fulfill({ json: { items: [queued, rejected], next: null } });
  await page.goto(list);
  await expect(page.getByText("inconsistent page of Actions runs")).toBeVisible();
  await expect(page.locator(".action-run-rows")).toHaveCount(0);

  const mismatched = structuredClone(a.run);
  mismatched.attempts[0]!.status = "failed";
  listReply = (r) => r.fulfill({ json: { items: [mismatched], next: null } });
  await page.goto(list);
  await expect(page.getByText("The server returned an unexpected response.")).toBeVisible();

  listReply = (r) => failure(r, 404, "not_found");
  await page.goto(list);
  await expect(page.getByText("Actions runs are unavailable on this server.")).toBeVisible();
  await expect(page.locator("body")).not.toContainText("No Actions runs");

  detailReply = (r) => r.fulfill({ json: queued });
  await page.goto(list + "/51");
  await expect(page.getByText("The server returned a different run.")).toBeVisible();
  detailReply = (r) => r.fulfill({ json: mismatched });
  await page.goto(list + "/51");
  await expect(page.getByText("The server returned an unexpected response.")).toBeVisible();
  detailReply = (r) => failure(r, 404, "not_found");
  await page.goto(list + "/51");
  await expect(page.getByText(/could not be found/)).toBeVisible();
  await page.goto(list + "/0");
  await expect(page.getByRole("heading", { name: "Page not found" })).toBeVisible();
  await page.goto(list + "/9007199254740993");
  await expect(page.getByRole("heading", { name: "Page not found" })).toBeVisible();
});

test("a late reply for the previous run never replaces the current one", async ({ page }) => {
  let resume!: () => void;
  const gate = new Promise<void>((r) => (resume = r));
  let slow = false;
  await open(page, list, {
    ...runRoutes([]),
    [api + "/53"]: async (r) => {
      if (slow) await gate;
      await r.fulfill({ json: rejected });
    },
  });
  slow = true;
  await link(page, "Run #3").click();
  await expect(page.getByText("Loading run")).toBeVisible();
  await page.goBack();
  await link(page, "Run #2").click();
  await expect(page.getByRole("heading", { name: "Run #2" })).toBeVisible();
  resume();
  await page.waitForTimeout(200);
  await expect(page.getByRole("heading", { name: "Run #2" })).toBeVisible();
  await expect(page.locator("body")).not.toContainText("approval fingerprint mismatch");
});

test("losing membership removes run data and sends no further run reads", async ({ page }) => {
  const reads: string[] = [];
  let denied = false;
  let resume!: () => void;
  const gate = new Promise<void>((r) => (resume = r));
  await open(page, list + "/51", {
    [repo]: async (r) => {
      if (denied) await gate;
      await r.fulfill({ json: denied ? visitor : { ...f.repo, role: "reader", can_push: false } });
    },
    ...runRoutes(reads, {
      [api + "/51"]: (r) =>
        denied ? failure(r, 403, "forbidden") : r.fulfill({ json: annotatedRun() }),
    }),
  });
  await expect(page.getByText("Attempt 2 of 2")).toBeVisible();
  await page.locator(".action-job summary").first().click();
  await expect(page.getByText("Lint ***", { exact: true })).toBeVisible();
  denied = true;
  const count = reads.length;
  try {
    await button(page, "Refresh run").click();
    await expect(page.locator("body")).not.toContainText("Attempt 2 of 2");
    await expect(page.locator("body")).not.toContainText("Lint ***");
  } finally {
    resume();
  }
  await expect(page.getByText("Only repository members can view Actions runs.")).toBeVisible();
  await expect(page.locator("body")).not.toContainText("inspect.yml");
  expect(reads.length).toBe(count);
});

test("guests get a sign-in link that returns to the run and its cursor", async ({ page }) => {
  let reads = 0;
  const privateRead = (r: Route) => {
    reads++;
    return failure(r, 403, "forbidden");
  };
  await open(page, list + "/51?before=52", {
    "/session": mock(f.logout),
    [repo]: mock(visitor),
    [api]: privateRead,
    [api + "/51"]: privateRead,
  });
  await expect(link(page, "Sign in").last()).toHaveAttribute(
    "href",
    "/login?next=" + encodeURIComponent(list + "/51?before=52"),
  );
  await page.goto(list);
  await expect(
    page.getByText("Sign in as a repository member to view Actions runs."),
  ).toBeVisible();
  expect(reads).toBe(0);
});

test("native Runs links to Actions runs without reading them", async ({ page }) => {
  const reads: string[] = [];
  await open(page, repo + "/runs", {
    [repo + "/automation/workflows"]: mock(s.workflows),
    [repo + "/automation/runs"]: mock({ items: [], next: null }),
    ...runRoutes(reads),
  });
  await expect(page.getByText("No runs yet.")).toBeVisible();
  await expect(link(page, "Actions policies")).toHaveAttribute("href", repo + "/actions");
  expect(reads).toEqual([]);
  await link(page, "Actions runs").click();
  await expect(page.locator(".action-run-rows > li")).toHaveCount(2);
  await page.locator(".action-runs .hint").getByRole("link", { name: "Runs" }).click();
  await expect(page.getByText("No runs yet.")).toBeVisible();
  expect(reads).toEqual([api]);
});

test("long labels wrap at 320px in light and dark themes", async ({ page }) => {
  const long = structuredClone(waiting());
  const job = long.latest_attempt.jobs[0]!;
  job.name = "build " + "x".repeat(140);
  job.call_path = ".github/workflows/" + "reusable-".repeat(20) + ".yml@build";
  job.steps[0]!.step_id = "step-".repeat(60);
  job.steps[0]!.name = "Greet " + "y".repeat(160);
  long.path = ".github/workflows/" + "long-name-".repeat(20) + ".yml";
  await open(page, list + "/51", {
    ...runRoutes([], {
      [api + "/51"]: mock(long),
      [api]: mock({ items: [long], next: null }),
    }),
  });
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.setViewportSize(small);
    await page.goto(list + "/51");
    await expect(page.getByRole("heading", { name: "Run #1" })).toBeVisible();
    await page.locator(".action-job").first().locator("summary").click();
    await expect(page.getByText("step-step-", { exact: false }).first()).toBeVisible();
    await expect(page.getByRole("list", { name: /Pending reviews/ })).toBeVisible();
    await fits(page);
    await capture(page, "actions-runs-detail-phone-" + scheme);
    await page.goto(list);
    await expect(page.locator(".action-run-rows > li")).toHaveCount(1);
    await fits(page);
    await capture(page, "actions-runs-list-phone-" + scheme);
    await page.setViewportSize({ width: 1280, height: 820 });
    await fits(page);
  }
});

function annotatedRun() {
  const data = structuredClone(a.run);
  const steps = data.latest_attempt.jobs[0]!.steps;
  Object.assign(steps[0]!.outputs, {
    privateKey: "privateValue",
    _annotations: [
      {
        level: "warning",
        title: "Lint ***",
        message: "Reported ***\n\u202e<img>",
        file: "https://example.org/" + "a".repeat(90),
        line: "***",
        col: "9",
      },
      { level: "error", matcher: "privateOwner", message: "Missing import" },
      ...Array.from({ length: 999 }, (_, i) => ({ level: "notice", message: "Note " + i })),
      { level: "notice", message: "x".repeat(510) + "a😀end" },
    ],
  });
  Object.assign(steps[1]!, {
    phase: "post",
    ordinal: 1,
    outputs: { _annotations: [{ level: "warning", message: "invalidPrivate", file: 9 }] },
  });
  return data;
}

test("published step annotations page locally by keyboard on the reused job", async ({ page }) => {
  const reads: string[] = [];
  await open(page, list + "/51", runRoutes(reads, { [api + "/51"]: mock(annotatedRun()) }));
  const summary = page.locator(".action-job summary").first();
  await summary.focus();
  await expect(page.locator("body")).not.toContainText("Lint ***");
  await page.keyboard.press("Enter");
  const first = page.locator(".action-step").first();
  await expect(first).toContainText("Lint ***");
  await expect(first).toContainText("2 outputs");
  await expect(first.getByRole("list", { name: "Annotations" }).getByRole("listitem")).toHaveCount(
    5,
  );
  await expect(first).toContainText("warning");
  await expect(first).toContainText("https://example.org/");
  await expect(first).toContainText("Reported ***\\n\\u202e<img>");
  await expect(first).toContainText("Line ***");
  await expect(first).toContainText("Column 9");
  await expect(first).toContainText("Missing import");
  await expect(first.locator("a, img")).toHaveCount(0);
  await expect(first).not.toContainText("Note 998");
  const post = page.locator(".action-step").nth(1);
  await expect(post).toContainText("post 1");
  await expect(post).toContainText("Could not read annotations");
  expect(await page.content()).not.toMatch(
    /privateKey|privateValue|privateOwner|invalidPrivate|step-output-value/,
  );
  for (const colorScheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme });
    await page.setViewportSize(small);
    await capture(page, "actions-annotations-" + colorScheme);
  }
  await button(page, "Last annotations").focus();
  await page.keyboard.press("Enter");
  await expect(first).toContainText("Note 998");
  await expect(first).not.toContainText("😀end");
  await button(page, "Next message part").focus();
  await page.keyboard.press("Enter");
  await expect(first).toContainText("😀end");
  await fits(page);
  await button(page, "Previous message part").click();
  await button(page, "Previous annotations").click();
  await expect(first).not.toContainText("Note 998");
  expect(reads).toEqual([api + "/51"]);
});
