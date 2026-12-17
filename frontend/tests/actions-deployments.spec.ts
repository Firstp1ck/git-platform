import { expect, test, type Route } from "@playwright/test";
import a from "../../wiki/fixtures/actions.json" with { type: "json" };
import f from "../../wiki/fixtures/responses.json" with { type: "json" };
import { open, repo, failure, capture } from "./fixtures";

const actions = repo + "/actions";
const list = actions + "/deployments";

test("members open deployment history from Actions", async ({ page }) => {
  await open(page, actions, {
    [actions]: (r) => r.fulfill({ json: a.policies }),
    [list]: (r) => r.fulfill({ json: { items: [], next: null } }),
  });
  const link = page.getByRole("link", { name: "Deployments", exact: true });
  await expect(link).toHaveAttribute("href", list);
  await link.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByText("No deployments recorded yet.")).toBeVisible();
});

const time = "2026-12-17T12:00:00.125Z";
const url = "https://example.invalid/" + "z".repeat(460);
const row = {
  id: 15,
  environment: "Prod",
  revision: 14,
  run_id: 71,
  attempt_number: 2,
  job_id: 56,
  job: "deploy",
  matrix_key: "x".repeat(128),
  sha: "a".repeat(40),
  ref: "refs/heads/main",
  actor: "alex",
  reviewer: "lab",
  decided_at: time,
  url,
  digest: "b".repeat(64),
  created_at: time,
  state: "failure",
  receiver_state: "rejected",
};
const status = {
  state: "waiting",
  source: "server",
  description: "",
  environment_url: "",
  log_url: "",
  created_at: time,
};
const comment = "<img src='https://example.invalid/trigger'>" + "y".repeat(800);
const detail = {
  ...row,
  comment: "Ready for review",
  statuses: [
    status,
    { ...status, state: "queued" },
    { ...status, state: "in_progress" },
    { ...status, state: "success", environment_url: url },
    {
      ...status,
      state: "success",
      source: "job",
      description: "<script>alert(1)</script>",
      log_url: url,
    },
    { ...status, state: "pending", source: "receiver" },
    { ...status, state: "failure", source: "receiver" },
  ],
  request: {
    receiver: "west",
    state: "rejected",
    reason: "",
    attempt_count: 4,
    attempt_limit: 4,
    created_at: time,
    resolved_at: time,
    resolvable: false,
    resolution: { state: "rejected", actor: "owner", comment, created_at: time },
    attempts: [1, 2, 3, 4].map((number) => ({
      number,
      started_at: time,
      finished_at: time,
      outcome: "timeout",
      http_status: null,
      checks: 2,
      checked_at: time,
      check_outcome: "absent",
      check_status: 404,
    })),
  },
};
const record = list + "/15";
const scope = "?environment=PROD&before=20";
const visitor = {
  ...f.repo,
  role: "visitor",
  visibility: "public",
  can_collaborate: false,
  can_administer: false,
  can_push: false,
};

test("filter, page, open, refresh and return to the same deployment page by keyboard", async ({
  page,
}) => {
  const reads: string[] = [];
  await open(page, list, {
    [list]: (r, q) => {
      reads.push(q.toString());
      return r.fulfill({
        json: q.has("before")
          ? { items: [row], next: null }
          : { items: [{ ...row, id: 20 }], next: 20 },
      });
    },
    [record]: (r, q) => {
      expect(q.size).toBe(0);
      reads.push("detail");
      return r.fulfill({ json: detail });
    },
  });
  const filter = page.getByLabel("Environment", { exact: true });
  await filter.fill("PROD");
  await filter.press("Enter");
  await expect(page).toHaveURL(list + "?environment=PROD");
  await expect(page.getByRole("link", { name: "Older" })).toHaveAttribute("href", list + scope);
  await expect(filter).toBeFocused({ timeout: 1500 });
  await page.getByRole("link", { name: "Older" }).press("Enter");
  await expect(page).toHaveURL(list + scope);
  await page.getByRole("link", { name: "Deployment #15" }).press("Enter");
  await expect(page).toHaveURL(record + scope);
  await expect(page.getByText(comment)).toBeVisible();
  await expect(page.getByRole("link", { name: "Run ID 71" })).toHaveAttribute(
    "href",
    actions + "/runs/71",
  );
  await expect(page.getByText(/Original attempt 2/)).toBeVisible();
  await page.getByRole("button", { name: "Refresh deployment", exact: true }).press("Enter");
  await expect.poll(() => reads.filter((x) => x === "detail").length).toBe(2);
  await page.getByRole("link", { name: "Back to deployments" }).press("Enter");
  await expect(page).toHaveURL(list + scope);
  await expect(filter).toHaveValue("PROD");
  await page.goBack();
  await expect(page.getByText(comment)).toBeVisible();
  await page.goBack();
  await page.getByRole("link", { name: "Newest" }).click();
  await expect(page).toHaveURL(list + "?environment=PROD");
  await expect(page.getByText("Deployment #20")).toBeVisible();
  expect(reads).toContain(scope.slice(1));
});

test("submitting a new filter removes the previous links before navigation", async ({ page }) => {
  await open(page, list, {
    [list]: (r, q) => r.fulfill({ json: { items: q.has("environment") ? [] : [row], next: null } }),
  });
  const result = page.getByRole("link", { name: "Deployment #15" });
  await expect(result).toBeVisible();
  const filter = page.getByLabel("Environment", { exact: true });
  await filter.fill("staging");
  const stale = await result.evaluate(async (link) => {
    document.querySelector<HTMLFormElement>(".deployments form")!.requestSubmit();
    await Promise.resolve();
    return link.isConnected;
  });
  expect(stale).toBe(false);
  await expect(page.getByText("No deployments for this environment.")).toBeVisible();
  await page.goBack();
  await expect(filter).toHaveValue("");
  await expect(result).toBeVisible();
});

test("job status controls stay visible as text beside the receiver history", async ({ page }) => {
  const statuses = detail.statuses.map((s) =>
    s.source === "job" ? { ...s, description: "left\0right\u202e" } : s,
  );
  await open(page, record, { [record]: (r) => r.fulfill({ json: { ...detail, statuses } }) });
  await expect(page.getByText("left\\u0000right\\u202e")).toBeVisible({ timeout: 1500 });
  await expect(page.getByText(comment)).toBeVisible();
});

test("the full history stays readable, inert and read-only at 320px in both themes", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 780 });
  const writes: string[] = [];
  page.on("request", (r) => {
    if (r.method() !== "GET") writes.push(r.url());
  });
  await open(page, list, {
    [list]: (r) => r.fulfill({ json: { items: [row], next: null } }),
    [record]: (r) => r.fulfill({ json: detail }),
  });
  for (const colorScheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme });
    const link = page.getByRole("link", { name: "Deployment #15" });
    await expect(link).toBeVisible();
    await capture(page, "deployments-list-" + colorScheme);
    await link.press("Enter");
    const view = page.locator(".deployments");
    await expect(view.getByText(comment)).toBeVisible();
    await expect(view.locator("dt").filter({ hasText: "Job outcome" }).locator("+ dd")).toHaveText(
      "success",
    );
    await expect(
      view.locator("dt").filter({ hasText: "Receiver delivery" }).locator("+ dd"),
    ).toHaveText("rejected");
    await expect(view.getByText("Job report · success")).toBeVisible();
    await expect(view.getByText("<script>alert(1)</script>")).toBeVisible();
    await expect(view.getByText(/Latest check · absent · HTTP 404/)).toHaveCount(4);
    await expect(view.locator("a[href^=http], img, script, form")).toHaveCount(0);
    await expect(view.getByRole("button")).toHaveCount(1);
    await capture(page, "deployment-detail-" + colorScheme);
    await page.goBack();
  }
  expect(writes).toEqual([]);
});

test("a guest returns to the filtered record and a visitor cannot read it", async ({ page }) => {
  let guest = true,
    reads = 0;
  await open(page, record + scope, {
    "/session": (r) => r.fulfill({ json: guest ? f.logout : f.session }),
    [repo]: (r) => r.fulfill({ json: visitor }),
    [record]: (r) => {
      reads++;
      return r.fulfill({ json: detail });
    },
  });
  await expect(page.getByRole("alert").getByRole("link", { name: "Sign in" })).toHaveAttribute(
    "href",
    "/login?next=" + encodeURIComponent(record + scope),
  );
  guest = false;
  await page.reload();
  await expect(page.getByText(/Only repository members can view deployments/)).toBeVisible();
  expect(reads).toBe(0);
});

test("a membership check removes history immediately and prevents another private read", async ({
  page,
}) => {
  let deny = false,
    reads = 0;
  let release!: () => void;
  const gate = new Promise<void>((resolve) => (release = resolve));
  await open(page, record, {
    [repo]: async (r) => {
      if (deny) await gate;
      await r.fulfill({ json: deny ? visitor : f.repo });
    },
    [record]: (r) => {
      reads++;
      return r.fulfill({ json: detail });
    },
  });
  await expect(page.getByText(comment)).toBeVisible();
  deny = true;
  try {
    await page.getByRole("button", { name: "Refresh deployment" }).click();
    await expect(page.locator("body")).not.toContainText(comment);
  } finally {
    release();
  }
  await expect(page.getByText(/Only repository members can view deployments/)).toBeVisible();
  expect(reads).toBe(1);
});

test("malformed responses and unavailable servers replace all previous data without retry", async ({
  page,
}) => {
  let reads = 0;
  await open(page, record, {
    [record]: (r: Route) => {
      switch (++reads) {
        case 1:
          return r.fulfill({ json: detail });
        case 2:
          return r.fulfill({ json: { ...detail, id: 71 } });
        case 3:
          return failure(r, 404, "not_found");
        default:
          return failure(r, 403, "forbidden");
      }
    },
  });
  await expect(page.getByText(comment)).toBeVisible();
  const refresh = page.getByRole("button", { name: "Refresh deployment" });
  await refresh.click();
  await expect(page.getByText(/invalid deployment data/)).toBeVisible();
  await expect(page.locator("body")).not.toContainText(comment);
  await refresh.click();
  await expect(page.getByText(/Deployment not found/)).toBeVisible();
  await refresh.click();
  await expect(page.getByText(/Only repository members can view deployments/)).toBeVisible();
  expect(reads).toBe(4);
});

test("a late filtered page cannot replace a newer selection", async ({ page }) => {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => (release = resolve));
  let started = false;
  await open(page, list, {
    [list]: async (r, q) => {
      if (q.get("environment") === "Prod") {
        started = true;
        await gate;
        await r.fulfill({ json: { items: [row], next: null } });
      } else await r.fulfill({ json: { items: [], next: null } });
    },
  });
  const filter = page.getByLabel("Environment", { exact: true });
  try {
    await filter.fill("Prod");
    await filter.press("Enter");
    await expect.poll(() => started).toBe(true);
    await filter.fill("QA");
    await filter.press("Enter");
    await expect(page.getByText("No deployments for this environment.")).toBeVisible();
  } finally {
    release();
  }
  await expect(filter).toHaveValue("QA");
  await expect(page.getByRole("link", { name: "Deployment #15" })).toHaveCount(0);
});

test("Back discards a slow record even if its response arrives on another deployment", async ({
  page,
}) => {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => (release = resolve));
  let started = false;
  const stale = "Comment for a different deployment";
  await open(page, list, {
    [list]: (r) => r.fulfill({ json: { items: [{ ...row, id: 16 }, row], next: null } }),
    [list + "/16"]: async (r) => {
      started = true;
      await gate;
      await r.fulfill({ json: { ...detail, id: 16, comment: stale } });
    },
    [record]: (r) => r.fulfill({ json: detail }),
  });
  try {
    await page.getByRole("link", { name: "Deployment #16" }).click();
    await expect.poll(() => started).toBe(true);
    await page.goBack();
    await page.getByRole("link", { name: "Deployment #15" }).click();
    await expect(page.getByText(comment)).toBeVisible();
  } finally {
    release();
  }
  await expect(page.getByText(stale)).toHaveCount(0);
  await expect(page.getByText(comment)).toBeVisible();
});

test("empty, old and malformed list replies stay on the requested page", async ({ page }) => {
  let reads = 0;
  await open(page, list + scope, {
    [list]: (r, q) => {
      expect(q.toString()).toBe(scope.slice(1));
      switch (++reads) {
        case 1:
          return r.fulfill({ json: { items: [], next: null } });
        case 2:
          return failure(r, 404, "not_found");
        default:
          return r.fulfill({
            json: { items: [{ ...row, environment: "private-other-environment" }], next: null },
          });
      }
    },
  });
  await expect(page.getByText("No older deployments.")).toBeVisible();
  const refresh = page.getByRole("button", { name: "Refresh deployments" });
  await refresh.click();
  await expect(page.getByText("Deployment history is unavailable on this server.")).toBeVisible();
  await refresh.click();
  await expect(page.getByText(/invalid deployment data/)).toBeVisible();
  await expect(page.locator("body")).not.toContainText("private-other-environment");
  await expect(page).toHaveURL(list + scope);
  expect(reads).toBe(3);
});
