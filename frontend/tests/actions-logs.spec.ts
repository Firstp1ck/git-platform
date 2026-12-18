import f from "../../wiki/fixtures/responses.json" with { type: "json" };
import { expect, test, type Route } from "@playwright/test";
import a from "../../wiki/fixtures/actions.json" with { type: "json" };
import { open, repo, capture } from "./fixtures";

const run = repo + "/actions/runs/51";
const logs = run + "/jobs/103/logs";
const endpoint = run + "/logs";
const mock = (json: unknown) => (r: Route) => r.fulfill({ json });

test("a reused job opens its own log by keyboard and keeps the list cursor", async ({ page }) => {
  const reads: string[] = [];
  await open(page, run + "?before=52", {
    [run]: mock(a.run),
    [endpoint]: (r, q) => {
      reads.push(r.request().method() + " " + q);
      return r.fulfill({ json: a.logs });
    },
  });
  const link = page.getByRole("link", { name: /View log/ });
  await expect(link).toHaveAttribute("href", logs + "?before=52");
  expect(reads).toEqual([]);
  await link.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByText("Preparing workspace")).toBeVisible();
  await expect(page.getByText("Attempt 2", { exact: false })).toBeVisible();
  await expect(page.getByText("red\\ttab \\u202e end")).toBeVisible();
  await capture(page, "actions-logs");
  await page.getByRole("link", { name: "Back to run" }).click();
  await expect(page).toHaveURL(run + "?before=52");
  await expect(page.getByRole("link", { name: "Back to Actions runs" })).toHaveAttribute(
    "href",
    repo + "/actions/runs?before=52",
  );
  expect(reads).toEqual(["GET job=103"]);
});

test("local literal search, long lines, controls and paging fit a narrow screen", async ({
  page,
}) => {
  const content = "<img src=x>\u001b\n" + "x\n".repeat(200) + "z".repeat(5000) + "[a].*";
  const data = {
    ...a.logs,
    truncated: true,
    chunks: [{ ...a.logs.chunks[0], content, line_count: 202, truncated: true }],
  };
  let reads = 0;
  await open(page, logs, {
    [endpoint]: (r) => {
      reads++;
      return r.fulfill({ json: data });
    },
  });
  const rows = page.getByRole("list", { name: "Log lines" }).getByRole("listitem");
  await expect(rows).toHaveCount(100);
  await expect(rows.first()).toContainText("<img src=x>\\u001b");
  await expect(rows.locator("img")).toHaveCount(0);
  await page.getByRole("button", { name: "Next page" }).click();
  await expect(rows.first()).toContainText("L101");
  const field = page.getByLabel("Find text");
  await field.fill("a".repeat(201));
  await field.press("Enter");
  await expect(page.getByText("Enter 1–200 characters to search.")).toBeVisible();
  await field.fill("private-search");
  await field.press("Enter");
  await expect(page.getByText("No matches.")).toBeVisible();
  expect(page.url()).toMatch(/\/jobs\/103\/logs$/);
  const stored = await page.evaluate(() => JSON.stringify({ ...localStorage, ...sessionStorage }));
  expect(stored).not.toContain("private-search");
  expect(stored).not.toContain("zzzzzz");
  await field.fill("[a].*");
  await field.press("Enter");
  await expect(rows).toHaveCount(3);
  await expect(rows.last()).toContainText("L202");
  await expect(rows.last()).toContainText("[a].*");
  await expect(page.getByText("The server truncated", { exact: false })).toBeVisible();
  await page.getByLabel("Context lines").selectOption("0");
  await page.getByRole("button", { name: "Search", exact: true }).click();
  await expect(rows).toHaveCount(1);
  await page.setViewportSize({ width: 320, height: 780 });
  for (const colorScheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme });
    await capture(page, "actions-logs-phone-" + colorScheme);
  }
  await page.getByRole("button", { name: "Previous part" }).click();
  await expect(rows).not.toContainText("[a].*");
  await page.getByRole("button", { name: "Next part" }).click();
  await expect(rows).toContainText("[a].*");
  await page.getByRole("button", { name: "Clear", exact: true }).click();
  await expect(field).toBeFocused();
  await expect(rows).toHaveCount(100);
  expect(reads).toBe(1);
});

test("retry reads only the requested job and keeps rejected responses private", async ({
  page,
}) => {
  const cases: [number, unknown, string][] = [
    [409, a.logs_unavailable, "Log unavailable"],
    [410, a.logs_expired, "has expired"],
    [404, { code: "not_found", detail: "secret" }, "Run or job not found"],
    [503, { code: "error", detail: "secret" }, "Could not load"],
    [200, { ...a.logs, job_id: 101 }, "invalid job log"],
    [200, { ...a.logs_empty, job_id: 103 }, "No log output"],
  ];
  const reads: string[] = [];
  await open(page, logs, {
    [endpoint]: (r, q) => {
      const [status, json] = cases[reads.length]!;
      reads.push(q.toString());
      return r.fulfill({ status, json });
    },
  });
  for (const [i, [, , message]] of cases.entries()) {
    if (i) await page.getByRole("button", { name: "Retry", exact: true }).click();
    await expect(page.getByText(message, { exact: false })).toBeVisible();
    await expect(page.locator("body")).not.toContainText("secret");
    await expect(page.locator("body")).not.toContainText("Preparing workspace");
    expect(reads).toEqual(Array(i + 1).fill("job=103"));
  }
});

const visitor = {
  ...f.repo,
  visibility: "public",
  role: "visitor",
  can_push: false,
  can_administer: false,
  can_collaborate: false,
};
test("guests keep a sign-in return and invalid IDs cause no reads", async ({ page }) => {
  let guest = true;
  let reads = 0;
  await open(page, logs + "?before=52", {
    "/session": (r) => r.fulfill({ json: guest ? f.logout : f.session }),
    [repo]: (r) => r.fulfill({ json: guest ? visitor : f.repo }),
    [endpoint]: (r) => {
      reads++;
      return r.fulfill({ json: a.logs });
    },
  });
  await expect(page.getByRole("link", { name: "Sign in", exact: true }).last()).toHaveAttribute(
    "href",
    "/login?next=" + encodeURIComponent(logs + "?before=52"),
  );
  guest = false;
  for (const path of [logs.replace("103", "01"), logs.replace("51", "9007199254740992")]) {
    await page.goto(path);
    await expect(page.getByRole("heading", { name: "Page not found" })).toBeVisible();
  }
  expect(reads).toBe(0);
});

test("refresh hides the reader immediately and lost membership stops private reads", async ({
  page,
}) => {
  let lost = false;
  let release!: () => void;
  const gate = new Promise<void>((resolve) => (release = resolve));
  let reads = 0;
  await open(page, logs, {
    [repo]: async (r) => {
      if (lost) await gate;
      await r.fulfill({ json: lost ? visitor : f.repo });
    },
    [endpoint]: (r) => {
      reads++;
      return r.fulfill({ json: a.logs });
    },
  });
  const field = page.getByLabel("Find text");
  await field.fill("private");
  const refresh = page.getByRole("button", { name: "Refresh log" });
  await refresh.click();
  await expect(field).toHaveValue("");
  await expect(page.getByText("Preparing workspace")).toBeVisible();
  expect(reads).toBe(2);
  lost = true;
  try {
    await refresh.click();
    await expect(field).toHaveCount(0);
    await expect(page.locator("body")).not.toContainText("Preparing workspace");
  } finally {
    release();
  }
  await expect(page.getByText("Only repository members can view Actions runs.")).toBeVisible();
  expect(reads).toBe(2);
});

test("a late log cannot replace a new selection and a 403 clears the reader", async ({ page }) => {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => (release = resolve));
  let replied!: () => void;
  const done = new Promise<void>((resolve) => (replied = resolve));
  let deny = false;
  const data = structuredClone(a.run);
  const second = data.latest_attempt.jobs[1]!;
  second.logs_available = true;
  second.logs_expired = false;
  second.published_at = a.logs.published_at;
  await open(page, run, {
    [run]: mock(data),
    [endpoint]: async (r, q) => {
      if (q.get("job") === "103") {
        await gate;
        try {
          await r.fulfill({ json: a.logs });
        } finally {
          replied();
        }
      } else if (deny)
        await r.fulfill({ status: 403, json: { code: "forbidden", detail: "private" } });
      else await r.fulfill({ json: { ...a.logs_empty, job_id: 104 } });
    },
  });
  await page.getByRole("link", { name: "View log for job 103" }).click();
  await expect(page.getByText("Loading job log")).toBeVisible();
  await page.goBack();
  await page.getByRole("link", { name: "View log for job 104" }).click();
  await expect(page.getByText("No log output", { exact: false })).toBeVisible();
  release();
  await done;
  await expect(page.locator("body")).not.toContainText("Preparing workspace");
  await expect(page.getByText("No log output", { exact: false })).toBeVisible();
  deny = true;
  await page.getByRole("button", { name: "Refresh log" }).click();
  await expect(page.getByText("Only repository members can view Actions runs.")).toBeVisible();
  await expect(page.getByText("No log output", { exact: false })).toHaveCount(0);
});

test("a session change removes the log and search before restoring a guest view", async ({
  page,
}) => {
  let guest = false;
  let reads = 0;
  await open(page, logs, {
    "/session": (r) => r.fulfill({ json: guest ? f.logout : f.session }),
    [repo]: (r) => r.fulfill({ json: guest ? visitor : f.repo }),
    [endpoint]: (r) => {
      reads++;
      return r.fulfill({ json: a.logs });
    },
  });
  const field = page.getByLabel("Find text");
  await field.fill("private");
  await expect(page.getByText("Preparing workspace")).toBeVisible();
  guest = true;
  await page.evaluate(() => new BroadcastChannel("git-platform-session").postMessage("changed"));
  await expect(
    page.getByText("Sign in as a repository member to view Actions runs."),
  ).toBeVisible();
  await expect(field).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText("Preparing workspace");
  expect(reads).toBe(1);
});
