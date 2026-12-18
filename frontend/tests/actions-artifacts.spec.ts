import { expect, test, type Page, type Route } from "@playwright/test";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import a from "../../wiki/fixtures/actions.json" with { type: "json" };
import f from "../../wiki/fixtures/responses.json" with { type: "json" };
import { failure, fits, open, repo } from "./fixtures";

const detail = repo + "/actions/runs/51";
const path = detail + "/artifacts";
const content = path + "/8/content";
const run = structuredClone(a.run);
run.status = run.latest_attempt.status = run.attempts[0]!.status = "succeeded";
for (const job of run.latest_attempt.jobs) {
  if (job.status === "waiting") job.status = "succeeded";
}
const bytes = Buffer.from([0, 255, 60, 62]);
const item = {
  id: 8,
  name: "résultat 🧪",
  size: bytes.length,
  sha256: createHash("sha256").update(bytes).digest("hex"),
  attempt_number: 1,
  job: "build",
  job_status: "succeeded",
  expires_at: "2099-01-01T00:00:00Z",
  expired: false,
  promotable: false,
};
const headers = {
  "Content-Type": "application/octet-stream",
  "Content-Length": String(bytes.length),
  "X-Content-SHA256": item.sha256,
};
const mock = (json: unknown) => (route: Route) => route.fulfill({ json });
const routes = {
  [repo]: mock({ ...f.repo, role: "reader", can_push: false, can_administer: false }),
  [detail]: mock(run),
  [path]: mock({ items: [item] }),
  [content]: (route: Route) => route.fulfill({ body: bytes, headers }),
};
const button = (page: Page, name: string) => page.getByRole("button", { name, exact: true });
const panel = (page: Page) => page.getByRole("region", { name: "Artifacts" });
const verify = (page: Page) => button(page, "Verify download");
const link = (page: Page) => page.getByRole("link", { name: "Download artifact-8" });

test("a reader verifies a reused output on demand and saves the exact bytes by ID", async ({
  page,
}, info) => {
  const reads: string[] = [];
  page.on("request", (r) => {
    if (r.url().includes("/artifacts") || r.method() !== "GET")
      reads.push(r.method() + " " + new URL(r.url()).pathname + new URL(r.url()).search);
  });
  await open(page, detail, {
    ...routes,
    [path]: mock({
      items: [{ ...item, id: 9, attempt_number: 2, job: "test", job_status: "failed" }, item],
    }),
  });
  await expect(page.locator(".action-job")).toHaveCount(4);
  await expect(button(page, "Artifacts")).toHaveAttribute("aria-expanded", "false");
  expect(reads).toEqual([]);
  await button(page, "Artifacts").press("Enter");
  await expect(panel(page).getByText(item.name, { exact: true })).toHaveCount(2);
  await expect(panel(page)).toContainText(item.sha256);
  await expect(panel(page)).toContainText("Attempt 1");
  await expect(panel(page)).toContainText("Attempt 2");
  await expect(panel(page)).toContainText("Not promotable");
  const listing = "GET /api/v1" + path;
  expect(reads).toEqual([listing]);
  await verify(page).press("Enter");
  await expect(link(page)).toBeFocused();
  const saved = page.waitForEvent("download");
  await link(page).press("Enter");
  const file = await saved;
  expect(file.suggestedFilename()).toBe("artifact-8");
  const target = info.outputPath("artifact-8");
  await file.saveAs(target);
  expect(await readFile(target)).toEqual(bytes);
  await button(page, "Dismiss").press("Enter");
  await expect(verify(page)).toBeFocused();
  expect(reads).toEqual([listing, "GET /api/v1" + content, listing]);
});

test("empty, unsupported and malformed listings leave jobs and controls available", async ({
  page,
}) => {
  let respond = (r: Route) => failure(r, 404, "not_found");
  await open(page, detail, { [detail]: mock(a.run), [path]: (r) => respond(r) });
  await button(page, "Artifacts").click();
  await expect(panel(page)).toContainText("server support");
  for (const [items, message] of [
    [[], "No artifacts"],
    [[item, { ...item, id: 7, sha256: "invalid" }], "invalid artifact list"],
    [[item], "latest attempt must succeed"],
  ] as const) {
    respond = mock({ items });
    await button(page, "Refresh artifacts").click();
    await expect(panel(page)).toContainText(message);
    await expect(verify(page)).toHaveCount(0);
    await expect(button(page, "Cancel run")).toBeVisible();
    await expect(button(page, "Dependency graph")).toBeVisible();
    await expect(page.getByRole("link", { name: "View log for job 103" })).toBeVisible();
  }
});

test("local paging keeps long identifiers and digests readable in both themes", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 780 });
  const items = Array.from({ length: 11 }, (_, i) => ({
    ...item,
    id: 11 - i,
    name: "a".repeat(117) + i,
    job: "b".repeat(128),
  }));
  let reads = 0;
  await open(page, detail, {
    ...routes,
    [path]: (r) => {
      reads++;
      return r.fulfill({ json: { items } });
    },
  });
  await button(page, "Artifacts").click();
  for (const colorScheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme });
    await expect(panel(page)).toContainText(items[0]!.name);
    await fits(page);
    await button(page, "Next artifacts").press("Enter");
    await expect(panel(page)).toContainText(items[10]!.name);
    await fits(page);
    await button(page, "Previous artifacts").press("Enter");
  }
  expect(reads).toBe(1);
});

test("corrupt, missing, ineligible and expired downloads never offer a file", async ({ page }) => {
  let respond = (r: Route) => r.fulfill({ headers, body: Buffer.from("oops") });
  await open(page, detail, { ...routes, [content]: (r) => respond(r) });
  await button(page, "Artifacts").click();
  await verify(page).click();
  await expect(panel(page)).toContainText("checksum");
  for (const [status, code, message] of [
    [404, "not_found", "not found"],
    [409, "artifact_not_downloadable", "not eligible"],
    [410, "artifact_expired", "Expired"],
  ] as const) {
    respond = (r) => failure(r, status, code);
    await verify(page).click();
    await expect(panel(page)).toContainText(message);
    await expect(link(page)).toHaveCount(0);
  }
  await expect(verify(page)).toHaveCount(0);
});

test("a redirect cannot substitute the bytes of another artifact", async ({ page }) => {
  const requests: string[] = [];
  page.on("request", (r) => {
    if (r.url().endsWith("/content")) requests.push(new URL(r.url()).pathname);
  });
  await open(page, detail, {
    ...routes,
    [content]: (r) =>
      r.fulfill({ status: 302, headers: { Location: "/api/v1" + path + "/7/content" } }),
    [path + "/7/content"]: routes[content]!,
  });
  await button(page, "Artifacts").click();
  await verify(page).click();
  await expect(panel(page)).toContainText("Could not verify");
  await expect(link(page)).toHaveCount(0);
  expect(requests).toEqual(["/api/v1" + content]);
});

test("a transfer deadline unlocks verification without offering a download", async ({ page }) => {
  await open(page, detail, routes);
  await button(page, "Artifacts").click();
  await expect(verify(page)).toBeEnabled();
  await page.evaluate(() => {
    AbortSignal.timeout = () => AbortSignal.abort(new DOMException("Deadline", "TimeoutError"));
  });
  await verify(page).click();
  await expect(panel(page)).toContainText("Verification timed out");
  await expect(link(page)).toHaveCount(0);
  await expect(verify(page)).toBeEnabled();
});

test("changed metadata or lost membership during verification blocks saving", async ({ page }) => {
  let reads = 0;
  await open(page, detail, {
    ...routes,
    [path]: (r) => {
      reads++;
      if (reads === 3) return failure(r, 403, "forbidden");
      return r.fulfill({ json: { items: [reads === 1 ? item : { ...item, job: "changed" }] } });
    },
  });
  await button(page, "Artifacts").click();
  await verify(page).click();
  await expect(panel(page)).toContainText("changed");
  await expect(link(page)).toHaveCount(0);
  await verify(page).click();
  await expect(page.getByText(/Only repository members can view Actions runs/)).toBeVisible();
  await expect(page.locator("body")).not.toContainText(item.name);
  await expect(page.locator(".action-job")).toHaveCount(0);
});

test("cancelling a pending recheck discards its late denial and allows a new selection", async ({
  page,
}) => {
  let release!: () => void, finish!: () => void;
  const gate = new Promise<void>((resolve) => (release = resolve));
  const handled = new Promise<void>((resolve) => (finish = resolve));
  let reads = 0;
  const items = [item, { ...item, id: 7, name: "second", promotable: true }];
  await open(page, detail, {
    ...routes,
    [path]: async (r) => {
      if (++reads !== 2) return r.fulfill({ json: { items } });
      await gate;
      try {
        await failure(r, 403, "forbidden");
      } finally {
        finish();
      }
    },
  });
  try {
    await button(page, "Artifacts").click();
    await verify(page).first().click();
    await expect.poll(() => reads).toBe(2);
    await expect(verify(page)).toBeDisabled();
    await expect(link(page)).toHaveCount(0);
    await button(page, "Cancel transfer").press("Enter");
    await expect(verify(page).first()).toBeFocused();
  } finally {
    release();
  }
  await handled;
  await verify(page).first().click();
  await expect(link(page)).toBeFocused();
  await expect(verify(page)).toBeDisabled();
  expect(reads).toBe(3);
});

test("expiry revokes verified bytes and retains diagnostic metadata", async ({ page }) => {
  const now = Date.now();
  await page.clock.install({ time: new Date(now) });
  await open(page, detail, {
    ...routes,
    [path]: mock({
      items: [
        { ...item, expires_at: new Date(now + 60000).toISOString() },
        { ...item, id: 7, expired: true },
      ],
    }),
  });
  await button(page, "Artifacts").click();
  await verify(page).click();
  await expect(link(page)).toBeVisible();
  const url = await link(page).getAttribute("href");
  await page.clock.fastForward(61000);
  await expect(panel(page).getByText(/Expired/)).toHaveCount(2);
  await expect(link(page)).toHaveCount(0);
  await expect(verify(page)).toHaveCount(0);
  expect(
    await page.evaluate(
      (src) =>
        fetch(src!).then(
          () => true,
          () => false,
        ),
      url,
    ),
  ).toBe(false);
});

test("dismissal, refresh, closure, account change and navigation revoke temporary URLs", async ({
  page,
}) => {
  let switched = false;
  let revoked = 0;
  await page.exposeFunction("noteRevocation", () => revoked++);
  await page.addInitScript(() => {
    const revoke = URL.revokeObjectURL;
    URL.revokeObjectURL = (url) => {
      revoke(url);
      (window as unknown as { noteRevocation: () => void }).noteRevocation();
    };
  });
  await open(page, detail, {
    ...routes,
    "/session": (r) => r.fulfill({ json: switched ? { ...f.session, user: "alex" } : f.session }),
    [repo + "/actions/runs"]: mock(a.runs),
  });
  await button(page, "Artifacts").click();
  for (const [index, action] of [
    "Dismiss",
    "Refresh artifacts",
    "Artifacts",
    "Refresh run",
    "Change account",
    "Leave",
  ].entries()) {
    if (index >= 3) await button(page, "Artifacts").click();
    await verify(page).click();
    await expect(link(page)).toBeVisible();
    if (action === "Change account") {
      switched = true;
      await page.evaluate(() =>
        new BroadcastChannel("git-platform-session").postMessage("changed"),
      );
    } else if (action === "Leave")
      await page.getByRole("link", { name: "Back to Actions runs" }).click();
    else await button(page, action).click();
    await expect.poll(() => revoked).toBe(index + 1);
    await expect(link(page)).toHaveCount(0);
    if (index >= 2) await expect(page.locator("body")).not.toContainText(item.name);
  }
});

test("repository loss during content fetch clears the run", async ({ page }) => {
  await open(page, detail, {
    ...routes,
    [content]: (r) => failure(r, 404, "repository_not_found"),
  });
  await button(page, "Artifacts").click();
  await verify(page).click();
  await expect(panel(page)).toHaveCount(0);
  await expect(page.locator(".action-job")).toHaveCount(0);
});

test("a visitor never reads the listing", async ({ page }) => {
  let reads = 0;
  await open(page, detail, {
    [repo]: mock({
      ...f.repo,
      visibility: "public",
      role: "visitor",
      can_push: false,
      can_administer: false,
      can_collaborate: false,
    }),
    [path]: (r) => {
      reads++;
      return r.fulfill({ json: { items: [item] } });
    },
  });
  await expect(page.getByText(/Only repository members can view Actions runs/)).toBeVisible();
  await expect(button(page, "Artifacts")).toHaveCount(0);
  expect(reads).toBe(0);
});

test("a missing, malformed or expired recheck cannot create a temporary URL", async ({ page }) => {
  let created = 0;
  await page.exposeFunction("noteCreation", () => created++);
  await page.addInitScript(() => {
    const create = URL.createObjectURL;
    URL.createObjectURL = (blob) => {
      (window as unknown as { noteCreation: () => void }).noteCreation();
      return create(blob);
    };
  });
  const replies = [[item], [], [item, { ...item, id: 7, size: 0 }], [{ ...item, expired: true }]];
  await open(page, detail, {
    ...routes,
    [path]: (r) => r.fulfill({ json: { items: replies.shift() } }),
  });
  await button(page, "Artifacts").click();
  for (const message of ["changed", "invalid artifact list", "Expired"]) {
    await verify(page).click();
    await expect(panel(page)).toContainText(message);
    await expect(link(page)).toHaveCount(0);
  }
  await expect(verify(page)).toHaveCount(0);
  expect(created).toBe(0);
});

test("closing the panel drops a late list without starting a transfer", async ({ page }) => {
  let release!: () => void, finish!: () => void;
  const gate = new Promise<void>((resolve) => (release = resolve));
  const handled = new Promise<void>((resolve) => (finish = resolve));
  let reads = 0;
  await open(page, detail, {
    ...routes,
    [path]: async (r) => {
      if (++reads > 1) return r.fulfill({ json: { items: [] } });
      await gate;
      try {
        await r.fulfill({ json: { items: [item] } });
      } finally {
        finish();
      }
    },
  });
  try {
    await button(page, "Artifacts").click();
    await expect.poll(() => reads).toBe(1);
    await button(page, "Artifacts").click();
    await button(page, "Artifacts").click();
    await expect(panel(page)).toContainText("No artifacts");
  } finally {
    release();
  }
  await handled;
  await expect(panel(page)).not.toContainText(item.name);
  await expect(verify(page)).toHaveCount(0);
});
