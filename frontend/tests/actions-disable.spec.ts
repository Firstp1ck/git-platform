import { expect, test, type Page, type Route } from "@playwright/test";
import a from "../../wiki/fixtures/actions.json" with { type: "json" };
import f from "../../wiki/fixtures/responses.json" with { type: "json" };
import { open, repo, capture, fits, failure } from "./fixtures";

const api = repo + "/actions";
const disable13 = api + "/13/disable";
const validate = api + "/validate";
const approve = api + "/approve";
const ci = ".github/workflows/ci.yml";
const sha = "5".repeat(40);
const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/;
const mock = (json: unknown) => (r: Route) => r.fulfill({ json });
const button = (p: Page, name: string) => p.getByRole("button", { name, exact: true });
const offer = (p: Page, path = ci) => button(p, "Disable workflow " + path);
const confirm = (p: Page) => button(p, "Confirm disable");
const panel = (p: Page) => p.locator(".disable-confirm");
const status = (p: Page) => p.locator(".disable-status");
const writer = { ...f.repo, role: "writer", can_push: true, can_administer: false };
const admin = { ...f.repo, role: "writer", can_push: true, can_administer: true };

const summary = <T extends { pins?: unknown }>({ pins: _, ...rest }: T) => rest;
const other = ".github/workflows/release.yml";
// The latest row for ci.yml is policy #13 v3; release.yml is already disabled.
const enabled = {
  items: [
    summary(a.approved),
    summary({ ...a.disabled, id: 9, version: 2, path: other, files: a.approved.files }),
  ],
};
const disabledList = { items: [summary(a.disabled), enabled.items[1]] };
const newer = { ...a.approved, id: 15, version: 5, source_commit: "6".repeat(40) };
const newerList = { items: [summary(newer), enabled.items[1]] };

type Body = { request_id: string };
type Reply = (r: Route) => Promise<void> | void;
function recorder(sent: Body[], reply: () => Reply) {
  return async (r: Route) => {
    expect(r.request().method()).toBe("POST");
    expect(r.request().headers()["content-type"]).toBe("application/json");
    expect(new URL(r.request().url()).search).toBe("");
    sent.push(r.request().postDataJSON());
    await reply()(r);
  };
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
function listing(state: { list: unknown; reads: number; down?: boolean }) {
  return (r: Route) => {
    state.reads++;
    if (state.down)
      return r.fulfill({
        status: 503,
        json: { code: "service_unavailable", detail: "List offline" },
      });
    return r.fulfill({ json: state.list });
  };
}
function expectBodies(bodies: Body[], count: number) {
  expect(bodies).toHaveLength(count);
  for (const body of bodies) {
    expect(Object.keys(body)).toEqual(["request_id"]);
    expect(body.request_id).toMatch(uuid);
    expect(JSON.stringify(body)).toBe(JSON.stringify(bodies[0]));
  }
}
const revision14 = {
  [api + "/14"]: mock(a.disabled),
  [api + "/14/history"]: mock({ items: [a.disabled, a.approved], next: null }),
};

test("the owner opens and cancels by keyboard without writing, then disables with one exact request", async ({
  page,
}) => {
  const sent: Body[] = [];
  const state = { list: enabled as unknown, reads: 0 };
  await open(page, api, {
    [api]: listing(state),
    [disable13]: recorder(sent, () => mock(a.disabled)),
    ...revision14,
  });
  const rows = page.getByRole("article");
  await expect(rows).toHaveCount(2);
  // Disabled rows and historical revisions offer no disable action.
  await expect(rows.nth(1).getByRole("button")).toHaveCount(0);
  await offer(page).focus();
  await page.keyboard.press("Enter");
  await expect(panel(page).getByRole("heading", { name: "Disable this workflow?" })).toBeVisible();
  await expect(button(page, "Cancel")).toBeFocused();
  await expect(panel(page)).toContainText(ci);
  await expect(panel(page)).toContainText("Version 3 · Policy #13");
  await expect(panel(page)).toContainText(sha);
  await expect(panel(page)).toContainText("Version 4, disabled");
  await expect(panel(page)).toContainText("new disabled revision");
  await expect(panel(page)).toContainText("Pending and waiting runs of this path are invalidated");
  await expect(panel(page)).toContainText("already started may keep running");
  await expect(panel(page)).toContainText("Actions API");
  await page.keyboard.press("Escape");
  await expect(panel(page)).toHaveCount(0);
  await expect(offer(page)).toBeFocused();
  await page.keyboard.press("Enter");
  await button(page, "Cancel").press("Enter");
  await expect(offer(page)).toBeFocused();
  await page.keyboard.press("Space");
  await page.keyboard.press("Escape");
  await page.waitForTimeout(150);
  expect(sent).toEqual([]);

  const reads = state.reads;
  state.list = disabledList;
  await offer(page).click();
  await confirm(page).focus();
  await page.keyboard.press("Enter");
  await expect(status(page).getByRole("heading")).toHaveText("Disablement recorded");
  await expect(status(page)).toBeFocused();
  expectBodies(sent, 1);
  const link = status(page).getByRole("link", { name: "Version 4 · Policy #14" });
  await expect(link).toHaveAttribute("href", api + "/14");
  await expect(status(page)).toContainText("A later change may have replaced this version");
  await expect(status(page)).toContainText("not stopped");
  await expect(rows.first()).toContainText("Disabled");
  await expect(rows.first()).toContainText("Version 4 · Policy #14");
  await expect(offer(page)).toHaveCount(0);
  expect(state.reads).toBeGreaterThan(reads);
  await expect(page.locator("body")).not.toContainText(sent[0]!.request_id);
  await capture(page, "actions-disable-done");
  await link.click();
  await expect(page).toHaveURL(api + "/14");
  // The revision page stays read-only.
  await expect(page.getByRole("button", { name: /disable/i })).toHaveCount(0);
  expectBodies(sent, 1);
});

test("members and non-owner administrators see no disable action", async ({ page }) => {
  let current: unknown = writer;
  await open(page, api, {
    [repo]: (r) => r.fulfill({ json: current }),
    [api]: mock(enabled),
  });
  await expect(page.getByRole("article")).toHaveCount(2);
  await expect(page.getByRole("button", { name: /^Disable workflow/ })).toHaveCount(0);
  current = admin;
  await button(page, "Refresh policies").click();
  await expect(page.getByRole("article")).toHaveCount(2);
  await expect(page.getByRole("button", { name: /^Disable workflow/ })).toHaveCount(0);
  current = f.repo;
  await button(page, "Refresh policies").click();
  await expect(offer(page)).toBeVisible();
});

test("a lost reply keeps the original target and request ID through a newer approval and a list outage", async ({
  page,
}) => {
  const sent: Body[] = [];
  const state = { list: enabled as unknown, reads: 0, down: false };
  let reply: Reply = (r) => r.abort("failed");
  await open(page, api, {
    [api]: listing(state),
    [disable13]: recorder(sent, () => reply),
    ...revision14,
  });
  await offer(page).click();
  await confirm(page).click();
  const shown = status(page);
  await expect(shown.getByRole("heading")).toHaveText("Disablement result unknown");
  await expect(shown.getByRole("alert")).toContainText("may or may not have been recorded");
  const id = sent[0]!.request_id;
  await expect(shown).toContainText(id);
  await expect(shown).toContainText("never targets a newer version");
  // While the result is unknown, no other disable can start.
  await expect(offer(page)).toHaveAttribute("aria-disabled", "true");
  await offer(page).click({ force: true });
  await expect(panel(page)).toHaveCount(0);
  await capture(page, "actions-disable-uncertain");

  // A refresh shows that another client approved a newer version. Retry still names #13.
  state.list = newerList;
  await button(page, "Refresh policies").click();
  await expect(page.getByRole("article").first()).toContainText("Policy #15");
  await expect(shown).toContainText(id);
  await expect(shown).toContainText("policy #13");
  reply = mock({ ...a.disabled, version: 6 });
  await button(page, "Retry disable").click();
  await expect(shown.getByRole("alert")).toContainText("did not confirm");
  reply = (r) => failure(r, 502, "bad_gateway");
  await button(page, "Retry disable").click();
  await expect(shown.getByRole("alert")).toContainText("may or may not have been recorded");
  state.down = true;
  await button(page, "Refresh policies").click();
  await expect(page.getByText("List offline")).toBeVisible();
  await expect(shown).toContainText(id);
  // The server replays the receipt it saved before the newer approval.
  reply = mock(a.disabled);
  await button(page, "Retry disable").click();
  await expect(shown.getByRole("heading")).toHaveText("Disablement recorded");
  await expect(shown).toContainText("A later change may have replaced this version");
  await expect(page.getByText("List offline")).toBeVisible();
  expectBodies(sent, 4);
  await expect(page.locator("body")).not.toContainText(id);
  state.down = false;
  await button(page, "Refresh policies").click();
  await expect(page.getByRole("article").first()).toContainText("Policy #15");
  await expect(shown).toContainText("Version 4 · Policy #14");
  await expect(offer(page)).toBeEnabled();
});

test("a session check or rate limit on retry keeps the original disable request", async ({
  page,
}) => {
  const sent: Body[] = [];
  let reply: Reply = (r) => r.abort("failed");
  await open(page, api, {
    [api]: mock(enabled),
    [disable13]: recorder(sent, () => reply),
  });
  await offer(page).click();
  await confirm(page).click();
  const shown = status(page);
  await expect(shown.getByRole("heading")).toHaveText("Disablement result unknown");
  const id = sent[0]!.request_id;
  reply = (r) => failure(r, 403, "csrf_failed");
  await button(page, "Retry disable").click();
  await expect(shown.getByRole("alert")).toContainText("Retry after the session refreshes");
  await expect(shown).toContainText(id);
  reply = (r) => failure(r, 429, "rate_limited");
  await button(page, "Retry disable").click();
  await expect(shown.getByRole("alert")).toContainText("Too many attempts");
  await expect(shown).toContainText(id);
  reply = mock(a.disabled);
  await button(page, "Retry disable").click();
  await expect(shown.getByRole("heading")).toHaveText("Disablement recorded");
  expectBodies(sent, 4);
});

test("mismatched receipts never count as success", async ({ page }) => {
  const sent: Body[] = [];
  let reply: unknown;
  await open(page, api, {
    [api]: mock(enabled),
    [disable13]: recorder(sent, () => mock(reply)),
  });
  const bad = [
    a.approved,
    { ...a.disabled, enabled: true },
    { ...a.disabled, id: 13 },
    { ...a.disabled, version: 3 },
    { ...a.disabled, path: other },
    { ...a.disabled, source_commit: "6".repeat(40) },
    { ...a.disabled, approval_fingerprint: "e".repeat(64) },
    { ...a.disabled, author: "someone" },
    { ...a.disabled, executable: true },
    summary(a.disabled),
  ];
  await offer(page).click();
  for (const [index, value] of bad.entries()) {
    reply = value;
    await (index ? button(page, "Retry disable") : confirm(page)).click();
    await expect(status(page).getByRole("heading")).toHaveText("Disablement result unknown");
    await expect(status(page)).not.toContainText("Disablement recorded");
  }
  expectBodies(sent, bad.length);
});

test("definitive refusals explain the next step, drop the request ID and need a new selection", async ({
  page,
}) => {
  const sent: Body[] = [];
  const state = { list: enabled as unknown, reads: 0 };
  let reply: Reply = () => {};
  await open(page, api, {
    [api]: listing(state),
    [disable13]: recorder(sent, () => reply),
  });
  const cases: [Reply, string, boolean][] = [
    [
      (r) => r.fulfill({ status: 409, json: a.policy_changed }),
      "newer version replaced policy #13",
      true,
    ],
    [(r) => r.fulfill({ status: 409, json: a.policy_disabled }), "already disabled", true],
    [
      (r) => r.fulfill({ status: 409, json: a.request_id_conflict }),
      "already used this request ID",
      false,
    ],
    [(r) => failure(r, 404, "not_found"), "could not find policy #13", false],
    [(r) => failure(r, 400, "invalid_input"), "refused the request", false],
  ];
  for (const [index, [next, text, refreshes]] of cases.entries()) {
    reply = next;
    const reads = state.reads;
    await offer(page).click();
    await confirm(page).click();
    const shown = status(page);
    await expect(shown.getByRole("heading")).toHaveText("Disable request refused");
    await expect(shown.getByRole("alert")).toContainText(text);
    await expect(page.locator("body")).not.toContainText(sent[index]!.request_id);
    await expect(button(page, "Retry disable")).toHaveCount(0);
    if (refreshes) await expect.poll(() => state.reads).toBeGreaterThan(reads);
    if (!index) await capture(page, "actions-disable-stale");
    await button(page, "Dismiss").click();
    await expect(shown).toHaveCount(0);
  }
  expect(sent).toHaveLength(cases.length);
  expect(new Set(sent.map((body) => body.request_id)).size).toBe(cases.length);
});

test("approval and disablement never overlap in confirmations or writes", async ({ page }) => {
  const sent: Body[] = [];
  const approvals: unknown[] = [];
  const slowApproval = held(a.approved);
  const slowDisable = held(a.disabled);
  let approveReply: Reply = slowApproval.reply;
  await open(page, api, {
    [api]: mock(enabled),
    [validate]: mock(a.preview),
    [approve]: async (r) => {
      approvals.push(r.request().postDataJSON());
      await approveReply(r);
    },
    [disable13]: recorder(sent, () => slowDisable.reply),
  });
  await button(page, "Preview workflow").click();
  await page.getByLabel("Workflow path").fill(ci);
  await page.getByLabel("Branch, ref or commit").fill("main");
  await button(page, "Validate").click();
  // Opening one confirmation closes the other.
  await button(page, "Approve workflow").click();
  await expect(page.locator(".approval-confirm:not(.disable-confirm)")).toBeVisible();
  await offer(page).click();
  await expect(panel(page)).toBeVisible();
  await expect(button(page, "Cancel")).toBeFocused();
  await expect(button(page, "Confirm approval")).toHaveCount(0);
  await button(page, "Approve workflow").click();
  await expect(button(page, "Confirm approval")).toBeVisible();
  await expect(button(page, "Cancel")).toBeFocused();
  await expect(panel(page)).toHaveCount(0);

  // A pending approval blocks disabling.
  await button(page, "Confirm approval").click();
  await expect(
    page.locator(".approval-status:not(.disable-status)").getByRole("heading"),
  ).toHaveText("Approving workflow");
  await expect(offer(page)).toHaveAttribute("aria-disabled", "true");
  await offer(page).click({ force: true });
  await expect(panel(page)).toHaveCount(0);
  slowApproval.release();
  await expect(
    page.locator(".approval-status:not(.disable-status)").getByRole("heading"),
  ).toHaveText("Approval recorded");

  // A pending disablement blocks approving and discards the stale preview, but keeps the draft.
  approveReply = mock(a.approved);
  await offer(page).click();
  await confirm(page).click();
  await expect(status(page).getByRole("heading")).toHaveText("Disabling workflow");
  await expect(page.locator(".approval-status:not(.disable-status)")).toHaveCount(0);
  await expect(page.getByLabel("Workflow path")).toHaveValue(ci);
  await expect(page.getByLabel("Branch, ref or commit")).toHaveValue("main");
  await button(page, "Validate").click();
  await button(page, "Approve workflow").click();
  await expect(page.getByText("Wait for the disablement result before approving.")).toBeVisible();
  await expect(button(page, "Confirm approval")).toHaveAttribute("aria-disabled", "true");
  await button(page, "Confirm approval").click({ force: true });
  // One leave warning covers the pending write.
  await page.getByRole("article").first().getByRole("link", { name: ci }).click();
  const guards = page.getByRole("alert").filter({ hasText: "Leaving discards" });
  await expect(guards).toHaveCount(1);
  await expect(guards).toContainText("this disablement");
  await guards.getByRole("button", { name: "Stay" }).click();
  slowDisable.release();
  await expect(status(page).getByRole("heading")).toHaveText("Disablement recorded");
  // The preview compared against policy #13 is stale once the disablement settles.
  await expect(page.locator(".preview-report")).toHaveCount(0);
  await expect(page.getByLabel("Workflow path")).toHaveValue(ci);
  await expect(button(page, "Approve workflow")).toHaveCount(0);
  await page.waitForTimeout(150);
  expect(approvals).toHaveLength(1);
  expectBodies(sent, 1);
});

test("a pending disablement survives a routine recheck, hides while checking and ignores duplicates", async ({
  page,
}) => {
  const sent: Body[] = [];
  const slow = held(a.disabled);
  let gate: Promise<void> | undefined;
  await open(page, api, {
    [repo]: async (r) => {
      if (gate) await gate;
      await r.fulfill({ json: f.repo }).catch(() => {});
    },
    [api]: mock(enabled),
    [disable13]: recorder(sent, () => slow.reply),
  });
  await offer(page).click();
  await confirm(page).click();
  await expect(status(page).getByRole("heading")).toHaveText("Disabling workflow");
  await expect(confirm(page)).toHaveCount(0);
  await offer(page).click({ force: true });
  await expect(panel(page)).toHaveCount(0);
  let resume!: () => void;
  gate = new Promise((resolve) => (resume = resolve));
  await button(page, "Refresh policies").click();
  await expect(page.getByText("Checking permissions…")).toBeVisible();
  await expect(status(page)).toHaveCount(0);
  await expect(page.getByRole("button", { name: /^Disable workflow/ })).toHaveCount(0);
  resume();
  gate = undefined;
  await expect(status(page).getByRole("heading")).toHaveText("Disabling workflow");
  slow.release();
  await expect(status(page).getByRole("heading")).toHaveText("Disablement recorded");
  await page.waitForTimeout(200);
  expectBodies(sent, 1);
});

test("losing ownership discards an unknown result, and a late reply after leaving is ignored", async ({
  page,
}) => {
  let current: unknown = f.repo;
  const sent: Body[] = [];
  let reply: Reply = (r) => r.abort("failed");
  await open(page, api, {
    [repo]: (r) => r.fulfill({ json: current }),
    [api]: mock(enabled),
    [disable13]: recorder(sent, () => reply),
    [api + "/13"]: mock(a.approved),
    [api + "/13/history"]: mock({ items: [a.approved], next: null }),
  });
  await offer(page).click();
  await confirm(page).click();
  const id = sent[0]!.request_id;
  await expect(status(page)).toContainText(id);
  current = writer;
  await button(page, "Refresh policies").click();
  await expect(page.getByRole("article").first()).toContainText("Policy #13");
  await expect(status(page)).toHaveCount(0);
  current = f.repo;
  await button(page, "Refresh policies").click();
  await expect(offer(page)).toBeVisible();
  await expect(page.locator("body")).not.toContainText(id);
  await expect(status(page)).toHaveCount(0);

  // A pending request abandoned by leaving the page cannot reappear on return.
  const slow = held(a.disabled);
  reply = slow.reply;
  await offer(page).click();
  await confirm(page).click();
  await expect(status(page).getByRole("heading")).toHaveText("Disabling workflow");
  await page.getByRole("article").first().getByRole("link", { name: ci }).click();
  const guard = page.getByRole("alert").filter({ hasText: "Leaving discards this disablement" });
  await guard.getByRole("button", { name: "Leave page" }).click();
  await expect(page).toHaveURL(api + "/13");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(ci);
  slow.release();
  await page.goBack();
  await expect(page.getByRole("article").first()).toBeVisible();
  await page.waitForTimeout(300);
  await expect(status(page)).toHaveCount(0);
  expect(sent).toHaveLength(2);
});

test("a refused disablement rechecks access and drops its state when ownership is gone", async ({
  page,
}) => {
  let current: unknown = f.repo;
  const sent: Body[] = [];
  await open(page, api, {
    [repo]: (r) => r.fulfill({ json: current }),
    [api]: mock(enabled),
    [disable13]: recorder(sent, () => (r) => {
      current = writer;
      return failure(r, 403, "forbidden");
    }),
  });
  await offer(page).click();
  await confirm(page).click();
  await expect(page.getByRole("article").first()).toContainText("Policy #13");
  await expect(page.getByRole("button", { name: /^Disable workflow/ })).toHaveCount(0);
  await expect(status(page)).toHaveCount(0);
  expect(sent).toHaveLength(1);
});

test("the confirmation and receipt fit at 320px and desktop in light and dark", async ({
  page,
}) => {
  const long = ".github/workflows/" + "release-and-deploy-".repeat(11) + "final.yml";
  const row = { ...summary(a.approved), path: long };
  const receipt = { ...a.disabled, path: long };
  await open(page, api, {
    [api]: mock({ items: [row] }),
    [api + "/13/disable"]: mock(receipt),
  });
  await offer(page, long).click();
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.setViewportSize({ width: 320, height: 780 });
    await fits(page);
    for (const name of ["Cancel", "Confirm disable"]) {
      const box = await button(page, name).boundingBox();
      expect(box!.x + box!.width).toBeLessThanOrEqual(320);
    }
    await capture(page, "actions-disable-confirm-phone-" + scheme);
    await page.setViewportSize({ width: 1280, height: 820 });
    await fits(page);
    await capture(page, "actions-disable-confirm-desktop-" + scheme);
  }
  await confirm(page).click();
  await expect(status(page).getByRole("heading")).toHaveText("Disablement recorded");
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.setViewportSize({ width: 320, height: 780 });
    await fits(page);
    const done = await button(page, "Done").boundingBox();
    expect(done!.x + done!.width).toBeLessThanOrEqual(320);
    await capture(page, "actions-disable-receipt-phone-" + scheme);
    await page.setViewportSize({ width: 1280, height: 820 });
    await fits(page);
  }
});

test("an unknown disablement result discards the preview but keeps the draft", async ({ page }) => {
  const sent: Body[] = [];
  await open(page, api, {
    [api]: mock(enabled),
    [validate]: mock(a.preview),
    [disable13]: recorder(sent, () => (r) => r.abort("failed")),
  });
  await button(page, "Preview workflow").click();
  await page.getByLabel("Workflow path").fill(ci);
  await page.getByLabel("Branch, ref or commit").fill("main");
  await button(page, "Validate").click();
  await expect(button(page, "Approve workflow")).toBeVisible();
  await offer(page).click();
  await confirm(page).click();
  await expect(status(page).getByRole("heading")).toHaveText("Disablement result unknown");
  await expect(page.locator(".preview-report")).toHaveCount(0);
  await expect(page.getByText("This preview may be out of date.")).toBeVisible();
  await expect(page.getByLabel("Workflow path")).toHaveValue(ci);
  await expect(page.getByLabel("Branch, ref or commit")).toHaveValue("main");
  await expect(page.getByLabel("Workflow path")).not.toHaveAttribute("readonly", "");
  // A fresh comparison is allowed, but approving waits for the disablement result.
  await button(page, "Validate").click();
  await button(page, "Approve workflow").click();
  await expect(button(page, "Confirm approval")).toHaveAttribute("aria-disabled", "true");
  expectBodies(sent, 1);
});
