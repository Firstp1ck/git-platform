import { expect, test, type Page, type Route } from "@playwright/test";
import a from "../../wiki/fixtures/actions.json" with { type: "json" };
import f from "../../wiki/fixtures/responses.json" with { type: "json" };
import { open, repo, capture, fits, failure } from "./fixtures";

const list = repo + "/actions";
const page1 = repo + "/actions/requirements";
const api = repo + "/actions/required_jobs";
const ci = ".github/workflows/ci.yml";
const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/;
const button = (p: Page, name: string) => p.getByRole("button", { name, exact: true });
const confirmPanel = (p: Page) => p.locator(".requirements-confirm");
const status = (p: Page) => p.locator(".requirements-status");
const current = (p: Page) =>
  p.locator("section", { has: p.getByRole("heading", { name: "Current rule" }) });
const branchBox = (p: Page) => p.getByRole("combobox", { name: "Branch name" });
const pathBox = (p: Page, n: number) =>
  p.getByRole("textbox", { name: "Job " + n + " workflow path" });
const jobBox = (p: Page, n: number) => p.getByRole("textbox", { name: "Job " + n + " ID" });
const queueOn = (p: Page) => p.getByRole("radio", { name: /^On:/ });
const queueOff = (p: Page) => p.getByRole("radio", { name: /^Off:/ });
const writer = { ...f.repo, role: "writer", can_push: true, can_administer: false };
const summary = <T extends { pins?: unknown }>({ pins: _, ...rest }: T) => rest;

type Body = { branch: string; version: string; jobs: string; queue: string; request_id: string };
type Reply = (r: Route) => Promise<void> | void;
type Server = {
  rule: Record<string, unknown>;
  reads: string[];
  sent: Body[];
  post: Reply;
  down?: Reply;
};
const mock = (json: unknown) => (r: Route) => r.fulfill({ json });
/** One handler for GET and POST on the same path, as the server routes them. */
function endpoint(server: Server) {
  return async (r: Route) => {
    const request = r.request();
    const url = new URL(request.url());
    if (request.method() === "GET") {
      server.reads.push(url.search);
      if (server.down) return server.down(r);
      // The fixture rule answers for whichever branch was asked.
      return r.fulfill({ json: { ...server.rule, branch: url.searchParams.get("branch") } });
    }
    expect(request.method()).toBe("POST");
    expect(request.headers()["content-type"]).toBe("application/json");
    expect(url.search).toBe("");
    server.sent.push(request.postDataJSON());
    await server.post(r);
  };
}
function serve(rule: Record<string, unknown>, post: Reply = mock(a.required)): Server {
  return { rule, reads: [], sent: [], post };
}
function held(json: unknown) {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => (release = resolve));
  const reply: Reply = async (r) => {
    await gate;
    await r.fulfill({ json }).catch(() => {});
  };
  return { reply, release };
}
function expectBodies(bodies: Body[], count: number, expected: Omit<Body, "request_id">) {
  expect(bodies).toHaveLength(count);
  for (const body of bodies) {
    expect(Object.keys(body)).toEqual(["branch", "version", "jobs", "queue", "request_id"]);
    expect(Object.values(body).every((value) => typeof value === "string")).toBe(true);
    expect(body.request_id).toMatch(uuid);
    expect({ ...body, request_id: "" }).toEqual({ ...expected, request_id: "" });
    expect(JSON.stringify(body)).toBe(JSON.stringify(bodies[0]));
  }
}
const without = ({ request_id: _, ...rest }: Body) => rest;
async function load(p: Page, branch = "main") {
  await branchBox(p).fill(branch);
  await p.getByRole("button", { name: /^(?:Load|Reload) rule$/ }).click();
  await expect(current(p).locator(".facts")).toBeVisible();
}
/** From the fixture rule at v3 (ci.yml lint and test) to the queue request's three jobs. */
async function queueDraft(p: Page) {
  await button(p, "Edit required jobs").click();
  await expect(pathBox(p, 2)).toHaveValue(ci);
  await button(p, "Add job").click();
  await expect(pathBox(p, 3)).toBeFocused();
  await pathBox(p, 3).fill(ci);
  await jobBox(p, 3).fill("call/build");
  await button(p, "Add job").click();
  await pathBox(p, 4).fill(ci + ".yml");
  await jobBox(p, 4).fill("test");
  // Row 1 is lint, sorted first by the server.
  await button(p, "Remove job 1").click();
}

test("an administrator follows the header link, loads a branch explicitly and replaces its jobs with queue checks", async ({
  page,
}) => {
  const server = serve(a.required, mock(a.required_queue));
  await open(page, list, {
    [list]: mock({ items: [summary(a.approved)] }),
    [api]: endpoint(server),
  });
  const link = page.getByRole("link", { name: "Required jobs", exact: true });
  await expect(link).toHaveAttribute("href", page1);
  await link.focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(page1);
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Required jobs");
  // Nothing is read until a branch is chosen.
  await expect(branchBox(page)).toHaveValue("");
  await page.waitForTimeout(150);
  expect(server.reads).toEqual([]);
  await branchBox(page).fill("main");
  await branchBox(page).press("Enter");
  await page.waitForTimeout(150);
  expect(server.reads).toEqual([]);
  await load(page);
  expect(server.reads).toEqual(["?branch=main"]);
  const rule = current(page);
  await expect(rule).toContainText("Rule version3");
  await expect(rule).toContainText("Queue checksOff");
  await expect(rule.locator(".requirements-jobs li")).toHaveCount(2);
  await expect(rule.locator(".requirements-jobs li").first()).toContainText(ci);
  await expect(rule.locator(".requirements-jobs li").first()).toContainText("lint");
  await expect(rule).toContainText("does not show whether the branch is protected");

  await queueDraft(page);
  await expect(page.getByText("pull_request").first()).toBeVisible();
  await expect(page.getByText("call/build").first()).toBeVisible();
  await expect(page.getByText("merge_group").first()).toBeVisible();
  await expect(page.getByText("not in Hybrid mode")).toBeVisible();
  // Enter in a field starts nothing, and the queue choice must be explicit.
  await jobBox(page, 3).press("Enter");
  await expect(confirmPanel(page)).toHaveCount(0);
  await expect(queueOn(page)).not.toBeChecked();
  await expect(queueOff(page)).not.toBeChecked();
  await button(page, "Review change").click();
  await expect(page.getByRole("alert")).toContainText("Choose whether queued merges");
  await expect(confirmPanel(page)).toHaveCount(0);
  await queueOn(page).check();
  await button(page, "Review change").click();
  const shown = confirmPanel(page);
  await expect(button(page, "Cancel")).toBeFocused();
  await expect(shown.getByRole("heading")).toHaveText("Replace the required jobs on main?");
  await expect(shown).toContainText("3, saved as 4");
  await expect(shown).toContainText("off → on");
  await expect(shown).toContainText("Added (2)");
  await expect(shown).toContainText("Removed (1)");
  await expect(shown).toContainText("Unchanged (1)");
  await expect(shown.getByRole("list", { name: "Removed jobs" })).toContainText("lint");
  await expect(shown.getByRole("list", { name: "Added jobs" })).toContainText(ci + ".yml");
  await expect(shown).toContainText("A job missing from the run blocks the merge");
  await expect(pathBox(page, 1)).toHaveAttribute("readonly", "");
  await page.keyboard.press("Escape");
  await expect(shown).toHaveCount(0);
  await expect(button(page, "Review change")).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(button(page, "Cancel")).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(shown).toHaveCount(0);
  expect(server.sent).toEqual([]);

  await button(page, "Review change").click();
  server.rule = a.required_queue;
  await button(page, "Replace required jobs").dblclick();
  await expect(status(page).getByRole("heading")).toHaveText("Change recorded");
  await expect(status(page)).toBeFocused();
  expectBodies(server.sent, 1, without(a.require_queue_request));
  await expect(status(page)).toContainText("recorded rule version 4");
  await expect(status(page).getByRole("list", { name: "Recorded jobs" })).toContainText(
    "call/build",
  );
  await expect(status(page)).toContainText("read again separately");
  // The current rule is read again on its own, and the draft is gone.
  await expect(rule).toContainText("Rule version4");
  await expect(rule).toContainText("Queue checksOn");
  expect(server.reads.length).toBeGreaterThanOrEqual(2);
  await expect(page.getByRole("heading", { name: /^Edit required jobs/ })).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText(server.sent[0]!.request_id);
  await capture(page, "actions-requirements-done");
  const stored = await page.evaluate(() => JSON.stringify({ ...localStorage, ...sessionStorage }));
  expect(stored).toBe("{}");
  expect(page.url()).not.toContain("branch");
  await button(page, "Done").click();
  await expect(status(page)).toHaveCount(0);
});

test("clearing is a separate confirmed action, and an empty replacement is refused", async ({
  page,
}) => {
  const server = serve(a.required_queue, mock(a.required_cleared));
  await open(page, page1, { [api]: endpoint(server) });
  await load(page);
  await button(page, "Clear required jobs").click();
  const shown = confirmPanel(page);
  await expect(button(page, "Cancel")).toBeFocused();
  await expect(shown.getByRole("heading")).toHaveText("Clear every required job on main?");
  await expect(shown).toContainText("4, saved as 5");
  await expect(shown).toContainText("on → off");
  await expect(shown).toContainText("Removed (3)");
  await expect(shown).not.toContainText("Added");
  await expect(shown).toContainText("queue checks are turned off");
  server.rule = a.required_cleared;
  await button(page, "Clear required jobs").click();
  await expect(status(page).getByRole("heading")).toHaveText("Change recorded");
  expectBodies(server.sent, 1, without(a.require_clear_request));
  await expect(status(page)).toContainText("recorded rule version 5");
  await expect(current(page)).toContainText("None. Merges into this branch");
  // Nothing left to clear, and removing every row never sends a clear.
  await expect(button(page, "Clear required jobs")).toHaveCount(0);
  await button(page, "Add required jobs").click();
  await expect(pathBox(page, 1)).toHaveValue("");
  await button(page, "Remove job 1").click();
  await queueOff(page).check();
  await button(page, "Review change").click();
  await expect(page.getByRole("alert")).toContainText("use Clear required jobs instead");
  await expect(confirmPanel(page)).toHaveCount(0);
  expect(server.sent).toHaveLength(1);
});

test("invalid, duplicate and excess rows are refused locally with the field focused", async ({
  page,
}) => {
  const server = serve(a.required);
  await open(page, page1, { [api]: endpoint(server) });
  await load(page);
  await button(page, "Edit required jobs").click();
  await queueOff(page).check();
  const review = () => button(page, "Review change").click();
  await pathBox(page, 1).fill(".github/workflows/sub/ci.yml");
  await review();
  await expect(page.getByRole("alert")).toContainText("Job 1 needs a path");
  await expect(pathBox(page, 1)).toBeFocused();
  await expect(pathBox(page, 1)).toHaveAttribute("aria-invalid", "true");
  // A path may contain a colon; the job ID is kept apart.
  await pathBox(page, 1).fill(".github/workflows/a:b.yml");
  await jobBox(page, 2).fill("bad key");
  await review();
  await expect(page.getByRole("alert")).toContainText("Job 2 needs a job ID");
  await expect(jobBox(page, 2)).toBeFocused();
  await jobBox(page, 2).fill(" test");
  await review();
  await expect(page.getByRole("alert")).toContainText("Job 2 needs a job ID");
  await jobBox(page, 2).fill("test");
  await pathBox(page, 2).fill(".github/workflows/a:b.yml");
  await jobBox(page, 1).fill("test");
  await review();
  await expect(page.getByRole("alert")).toContainText("Job 2 repeats");
  await expect(jobBox(page, 2)).toBeFocused();
  await jobBox(page, 2).fill("call/build");
  for (let n = 3; n <= 16; n++) {
    await button(page, "Add job").click();
    await pathBox(page, n).fill(ci);
    await jobBox(page, n).fill("job" + n);
  }
  await expect(button(page, "Add job")).toHaveAttribute("aria-disabled", "true");
  await expect(page.getByText("The list holds at most 16 jobs.")).toBeVisible();
  await button(page, "Add job").click({ force: true });
  await expect(page.locator(".requirements-row")).toHaveCount(16);
  await review();
  const shown = confirmPanel(page);
  await expect(shown).toContainText("Added (16)");
  await expect(shown).toContainText(".github/workflows/a:b.yml");
  await button(page, "Cancel").click();
  expect(server.sent).toEqual([]);
});

test("readers, writers, visitors and guests get no controls and no requirement reads", async ({
  page,
}) => {
  const server = serve(a.required);
  let repoReply: unknown = writer;
  let session: unknown = f.session;
  await open(page, list, {
    "/session": (r) => r.fulfill({ json: session }),
    [repo]: (r) => r.fulfill({ json: repoReply }),
    [list]: mock({ items: [summary(a.approved)] }),
    [api]: endpoint(server),
  });
  await expect(page.getByRole("article")).toHaveCount(1);
  await expect(page.getByRole("link", { name: "Required jobs" })).toHaveCount(0);
  await page.goto(page1);
  await expect(page.getByRole("alert")).toContainText("needs repository administration");
  await expect(branchBox(page)).toHaveCount(0);
  repoReply = { ...writer, role: "visitor", can_push: false };
  await page.goto(page1);
  await expect(page.getByRole("alert")).toContainText("Only repository members");
  session = { ...f.session, user: null };
  repoReply = { ...writer, role: "visitor", can_push: false, visibility: "public" };
  await page.goto(page1);
  // The banner offers its own sign-in link; this one belongs to the page.
  const signIn = page.locator("#main").getByRole("link", { name: "Sign in", exact: true });
  await expect(signIn).toHaveAttribute("href", "/login?next=" + encodeURIComponent(page1));
  await expect(branchBox(page)).toHaveCount(0);
  expect(server.reads).toEqual([]);
  expect(server.sent).toEqual([]);
});

test("an old server, a pre-queue reply and a malformed rule offer no change", async ({ page }) => {
  const server = serve(a.required);
  server.down = (r) => failure(r, 404, "not_found");
  await open(page, page1, { [api]: endpoint(server) });
  await branchBox(page).fill("main");
  await button(page, "Load rule").click();
  await expect(
    page.getByRole("status").filter({ hasText: "cannot manage required" }),
  ).toBeVisible();
  await expect(button(page, "Edit required jobs")).toHaveCount(0);
  server.down = mock({ branch: "main", version: 3, jobs: a.required.jobs });
  await button(page, "Reload rule").click();
  await expect(page.getByText("does not report queue checks")).toBeVisible();
  await expect(button(page, "Edit required jobs")).toHaveCount(0);
  await expect(button(page, "Clear required jobs")).toHaveCount(0);
  for (const bad of [
    { ...a.required, branch: "dev" },
    { ...a.required, version: "3" },
    { ...a.required, jobs: [...a.required.jobs].reverse() },
    { ...a.required, queue: "false" },
    { ...a.required_cleared, queue: true },
  ]) {
    server.down = mock(bad);
    await button(page, "Reload rule").click();
    await expect(current(page).getByRole("alert")).toContainText("unexpected response");
    await expect(current(page).getByRole("alert")).toContainText("no change can be proposed");
    await expect(button(page, "Edit required jobs")).toHaveCount(0);
  }
  expect(server.sent).toEqual([]);
});

test("branch names are encoded, a dirty draft asks before switching, and leaving is guarded", async ({
  page,
}) => {
  const server = serve(a.required);
  let gate: Promise<void> | undefined;
  await open(page, page1, {
    [repo]: async (r) => {
      if (gate) await gate;
      await r.fulfill({ json: f.repo }).catch(() => {});
    },
    [api]: endpoint(server),
  });
  await load(page, "feat/a+b c&d=é#%");
  expect(server.reads.at(-1)).toBe("?branch=feat%2Fa%2Bb%20c%26d%3D%C3%A9%23%25");
  await expect(current(page)).toContainText("feat/a+b c&d=é#%");
  await load(page, "main");
  await button(page, "Edit required jobs").click();
  await jobBox(page, 1).fill("lint2");
  // A routine permission check hides the draft and keeps it.
  let resume!: () => void;
  gate = new Promise((resolve) => (resume = resolve));
  await page.getByRole("button", { name: "Refresh access" }).click();
  await expect(page.getByText("Checking access…")).toBeVisible();
  await expect(branchBox(page)).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText(ci);
  resume();
  gate = undefined;
  await expect(jobBox(page, 1)).toHaveValue("lint2");
  await expect(branchBox(page)).toHaveValue("main");

  const reads = server.reads.length;
  await branchBox(page).fill("dev");
  await button(page, "Load rule").click();
  const ask = page.getByRole("group", { name: "Discard unsaved changes" });
  await expect(ask).toContainText("Discard the unsaved changes for main and load dev?");
  await expect(button(page, "Keep editing")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(ask).toHaveCount(0);
  await expect(jobBox(page, 1)).toHaveValue("lint2");
  expect(server.reads).toHaveLength(reads);

  await page.getByRole("link", { name: "Back to Actions" }).click();
  const guard = page
    .getByRole("alert")
    .filter({ hasText: "Leaving discards your unsaved changes" });
  await expect(guard).toBeVisible();
  await guard.getByRole("button", { name: "Stay" }).click();
  await expect(page).toHaveURL(page1);

  await button(page, "Load rule").click();
  await button(page, "Discard and load").click();
  await expect(current(page)).toContainText("Branchdev");
  expect(server.reads.at(-1)).toBe("?branch=dev");
  await expect(jobBox(page, 1)).toHaveCount(0);
  await branchBox(page).fill("bad\u0001name");
  await button(page, "Load rule").click();
  await expect(page.getByRole("alert")).toContainText("without control characters");
  expect(server.reads.at(-1)).toBe("?branch=dev");
  expect(server.sent).toEqual([]);
});

test("reviewing a draft cancels a pending branch switch and locks the reviewed branch", async ({
  page,
}) => {
  const server = serve(a.required, (r) => r.abort("failed"));
  await open(page, page1, { [api]: endpoint(server) });
  await load(page);
  await queueDraft(page);
  await queueOn(page).check();
  await branchBox(page).fill("dev");
  await button(page, "Load rule").click();
  await expect(button(page, "Discard and load")).toBeVisible();
  await button(page, "Review change").click();
  await expect(confirmPanel(page)).toContainText("main");
  await expect(button(page, "Discard and load")).toHaveCount(0);
  await expect(branchBox(page)).toHaveValue("main");
  await button(page, "Replace required jobs").click();
  await expect(button(page, "Retry change request")).toBeVisible();
  await expect(button(page, "Discard and load")).toHaveCount(0);
  await expect(branchBox(page)).toHaveAttribute("readonly", "");
  await button(page, "Reload rule").click();
  await expect(current(page).locator(".facts")).toBeVisible();
  expect(server.reads).toEqual(["?branch=main", "?branch=main"]);
  expectBodies(server.sent, 1, without(a.require_queue_request));
});

test("a lost reply keeps the original request through rule changes, outages, recovery and session checks", async ({
  page,
}) => {
  const server = serve(a.required, (r) => r.abort("failed"));
  await open(page, page1, { [api]: endpoint(server) });
  await load(page);
  await queueDraft(page);
  await queueOn(page).check();
  await button(page, "Review change").click();
  await button(page, "Replace required jobs").click();
  await expect(status(page).getByRole("heading")).toHaveText("Change result unknown");
  const id = server.sent[0]!.request_id;
  await expect(status(page)).toContainText(id);
  await expect(status(page)).toContainText("may or may not have been recorded");
  await capture(page, "actions-requirements-uncertain");
  // Edits, branch changes and new proposals are locked.
  await expect(pathBox(page, 1)).toHaveAttribute("readonly", "");
  await expect(branchBox(page)).toHaveAttribute("readonly", "");
  await expect(button(page, "Review change")).toHaveCount(0);
  await expect(button(page, "Clear required jobs")).toHaveCount(0);

  // Another session changes the rule; the retry still names version 3.
  server.rule = { ...a.required, version: 5 };
  await button(page, "Reload rule").click();
  await expect(current(page)).toContainText("Rule version5");
  await expect(button(page, "Retry change request")).toBeVisible();
  server.down = (r) => failure(r, 503, "service_unavailable");
  await button(page, "Reload rule").click();
  await expect(current(page).getByRole("alert")).toBeVisible();
  await expect(button(page, "Retry change request")).toBeVisible();
  server.down = undefined;

  const retry = () => button(page, "Retry change request").click();
  server.post = (r) => failure(r, 502, "bad_gateway");
  await retry();
  await expect(status(page).getByRole("heading")).toHaveText("Change result unknown");
  server.post = (r) => failure(r, 403, "csrf_failed");
  await retry();
  await expect(status(page)).toContainText("Retry after the session refreshes");
  server.post = (r) =>
    r.fulfill({ status: 429, json: { code: "rate_limited", detail: "Slow down" } });
  await retry();
  await expect(status(page)).toContainText("Nothing was changed by this attempt");
  await expect(button(page, "Retry change request")).toBeVisible();
  server.post = (r) => failure(r, 503, "recovery_required");
  await retry();
  await expect(status(page)).toContainText("repository recovery");
  await expect(status(page)).toContainText(id);
  await expect(status(page)).not.toContainText("Nothing was saved");
  await expect(branchBox(page)).toHaveAttribute("readonly", "");
  // The replayed receipt is the recorded state at version 4, older than the current rule.
  server.post = mock(a.required_queue);
  await retry();
  await expect(status(page).getByRole("heading")).toHaveText("Change recorded");
  await expect(status(page)).toContainText("recorded rule version 4");
  await expect(current(page)).toContainText("Rule version5");
  expectBodies(server.sent, 6, without(a.require_queue_request));
  expect(server.sent.every((body) => body.request_id === id)).toBe(true);
});

test("a mismatched or malformed receipt keeps the retry", async ({ page }) => {
  const server = serve(a.required, mock({ ...a.required_queue, version: 5 }));
  await open(page, page1, { [api]: endpoint(server) });
  await load(page);
  await queueDraft(page);
  await queueOn(page).check();
  await button(page, "Review change").click();
  await button(page, "Replace required jobs").click();
  await expect(status(page)).toContainText("The reply did not confirm the change");
  for (const bad of [
    { ...a.required_queue, queue: false },
    { ...a.required_queue, branch: "dev" },
    { ...a.required_queue, jobs: a.required_queue.jobs.slice(1) },
    { ...a.required_queue, extra: true },
    { code: "invalid_input" },
  ]) {
    server.post = mock(bad);
    await button(page, "Retry change request").click();
    await expect(status(page).getByRole("heading")).toHaveText("Change result unknown");
  }
  server.post = mock(a.required_queue);
  await button(page, "Retry change request").click();
  await expect(status(page).getByRole("heading")).toHaveText("Change recorded");
  expectBodies(server.sent, 7, without(a.require_queue_request));
});

test("a version conflict reloads the rule, keeps the draft and never rebases it silently", async ({
  page,
}) => {
  const server = serve(a.required);
  await open(page, page1, { [api]: endpoint(server) });
  await load(page);
  await button(page, "Edit required jobs").click();
  await button(page, "Add job").click();
  await pathBox(page, 3).fill(ci);
  await jobBox(page, 3).fill("build");
  await queueOff(page).check();
  await button(page, "Review change").click();
  server.rule = a.required_queue;
  server.post = (r) => r.fulfill({ status: 409, json: a.rule_changed });
  await button(page, "Replace required jobs").click();
  await expect(status(page).getByRole("heading")).toHaveText("Change refused");
  await expect(status(page)).toContainText("after version 3 was loaded, so nothing was saved");
  await expect(current(page)).toContainText("Rule version4");
  const warning = page.getByRole("alert").filter({ hasText: "The rule changed to version 4" });
  await expect(warning).toBeVisible();
  await expect(jobBox(page, 3)).toHaveValue("build");
  await expect(button(page, "Review change")).toHaveAttribute("aria-disabled", "true");
  await button(page, "Review change").click({ force: true });
  await expect(confirmPanel(page)).toHaveCount(0);
  await button(page, "Continue with version 4").click();
  await expect(warning).toHaveCount(0);
  await expect(queueOff(page)).not.toBeChecked();
  await button(page, "Review change").click();
  await expect(page.getByRole("alert").filter({ hasText: "Choose whether" })).toBeVisible();
  await queueOff(page).check();
  await button(page, "Review change").click();
  const shown = confirmPanel(page);
  await expect(shown).toContainText("4, saved as 5");
  await expect(shown).toContainText("on → off");
  await expect(shown.getByRole("list", { name: "Removed jobs" })).toContainText("call/build");
  server.post = (r) => failure(r, 400, "invalid_input");
  await button(page, "Replace required jobs").click();
  await expect(status(page)).toContainText("The server refused the change: Rejected invalid_input");
  // A definitive refusal unlocks the draft.
  await expect(pathBox(page, 1)).not.toHaveAttribute("readonly", "");
  expect(server.sent.map((body) => body.version)).toEqual(["3", "4"]);
  expect(server.sent[0]!.request_id).not.toBe(server.sent[1]!.request_id);
});

test("losing administration or leaving discards an unknown result, and late replies are ignored", async ({
  page,
}) => {
  let repoReply: unknown = f.repo;
  const server = serve(a.required, (r) => r.abort("failed"));
  await open(page, page1, {
    [repo]: (r) => r.fulfill({ json: repoReply }),
    [list]: mock({ items: [] }),
    [api]: endpoint(server),
  });
  await load(page);
  await button(page, "Clear required jobs").click();
  await button(page, "Clear required jobs").click();
  const id = server.sent[0]!.request_id;
  await expect(status(page)).toContainText(id);
  repoReply = writer;
  await page.getByRole("button", { name: "Refresh access" }).click();
  await expect(page.getByRole("alert")).toContainText("needs repository administration");
  await expect(status(page)).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText(ci);
  repoReply = f.repo;
  await page.getByRole("button", { name: "Refresh access" }).click();
  await expect(branchBox(page)).toHaveValue("");
  await expect(page.locator("body")).not.toContainText(id);
  await expect(status(page)).toHaveCount(0);

  const slow = held(a.required_cleared);
  server.post = slow.reply;
  await load(page);
  await button(page, "Clear required jobs").click();
  await button(page, "Clear required jobs").click();
  await expect(status(page).getByRole("heading")).toHaveText("Saving required jobs");
  await page.getByRole("link", { name: "Back to Actions" }).click();
  const guard = page.getByRole("alert").filter({ hasText: "Leaving discards this change request" });
  await guard.getByRole("button", { name: "Leave page" }).click();
  await expect(page).not.toHaveURL(page1);
  // An immediate Back right after leaving is swallowed by the router, as in the dispatch flow.
  await expect(page.getByText("No Actions policies approved yet.")).toBeVisible();
  slow.release();
  await page.goBack();
  await expect(branchBox(page)).toHaveValue("");
  await page.waitForTimeout(300);
  await expect(status(page)).toHaveCount(0);
  expect(server.sent).toHaveLength(2);
});

test("a refused change with lost access rechecks and drops private state", async ({ page }) => {
  let repoReply: unknown = f.repo;
  const server = serve(a.required, (r) => {
    repoReply = writer;
    return failure(r, 403, "forbidden");
  });
  await open(page, page1, {
    [repo]: (r) => r.fulfill({ json: repoReply }),
    [api]: endpoint(server),
  });
  await load(page);
  await button(page, "Clear required jobs").click();
  await button(page, "Clear required jobs").click();
  await expect(page.getByRole("alert").first()).toContainText(
    /needs repository administration|Only repository members/,
  );
  await expect(status(page)).toHaveCount(0);
  await expect(branchBox(page)).toHaveCount(0);
  expect(server.sent).toHaveLength(1);
});

test("the page, editor, confirmation and receipt fit at 320px and desktop in light and dark", async ({
  page,
}) => {
  const long = ".github/workflows/" + "release-and-deploy-".repeat(12) + "final.yml";
  const branch = "release/" + "very-long-branch-segment-".repeat(6) + "end";
  const rule = { branch, version: 3, jobs: [{ path: long, job: "build" }], queue: false };
  const server = serve(
    rule,
    mock({
      ...rule,
      version: 4,
      jobs: [...rule.jobs, { path: long, job: "call/a-very-long-nested-job-id/deploy-everything" }],
    }),
  );
  await open(page, page1, { [api]: endpoint(server) });
  await load(page, branch);
  await button(page, "Edit required jobs").click();
  await button(page, "Add job").click();
  await pathBox(page, 2).fill(long);
  await jobBox(page, 2).fill("call/a-very-long-nested-job-id/deploy-everything");
  await queueOff(page).check();
  const checkChoices = async () => {
    for (const choice of [queueOn(page), queueOff(page)]) {
      // A full-width radio leaves the label wrapping one character per line.
      const fraction = await choice.evaluate(
        (el) => el.clientWidth / el.parentElement!.clientWidth,
      );
      expect(fraction).toBeLessThan(0.25);
    }
  };
  const check = async (name: string, buttons: string[]) => {
    for (const scheme of ["light", "dark"] as const) {
      await page.emulateMedia({ colorScheme: scheme });
      await page.setViewportSize({ width: 320, height: 780 });
      await fits(page);
      if (name === "editor") await checkChoices();
      for (const label of buttons) {
        const box = await button(page, label).boundingBox();
        expect(box!.x + box!.width).toBeLessThanOrEqual(320);
      }
      await capture(page, "actions-requirements-" + name + "-phone-" + scheme);
      await page.setViewportSize({ width: 1280, height: 820 });
      await fits(page);
      if (name === "editor") await checkChoices();
      await capture(page, "actions-requirements-" + name + "-desktop-" + scheme);
    }
  };
  await check("editor", ["Add job", "Review change", "Remove job 2"]);
  await button(page, "Review change").click();
  await check("confirm", ["Cancel", "Replace required jobs"]);
  await button(page, "Replace required jobs").click();
  await expect(status(page).getByRole("heading")).toHaveText("Change recorded");
  await check("receipt", ["Done"]);
});
