import { expect, test, type Page, type Route } from "@playwright/test";
import a from "../../wiki/fixtures/actions.json" with { type: "json" };
import f from "../../wiki/fixtures/responses.json" with { type: "json" };
import { open, repo, capture, fits, failure } from "./fixtures";

const api = repo + "/actions";
const validate = api + "/validate";
const approve = api + "/approve";
const ci = ".github/workflows/ci.yml";
const sha = "5".repeat(40);
const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/;
const mock = (json: unknown) => (r: Route) => r.fulfill({ json });
const button = (p: Page, name: string) => p.getByRole("button", { name, exact: true });
const summary = (p: Page) => button(p, "Preview workflow");
const pathField = (p: Page) => p.getByLabel("Workflow path");
const refField = (p: Page) => p.getByLabel("Branch, ref or commit");
const offer = (p: Page) => button(p, "Approve workflow");
const confirm = (p: Page) => button(p, "Confirm approval");
const status = (p: Page) => p.locator(".approval-status");
const writer = { ...f.repo, role: "writer", can_push: true, can_administer: false };

type Body = { path: string; ref: string; version: string; request_id: string };
type Reply = (r: Route) => Promise<void> | void;
/** Records POST bodies for one endpoint and answers with the current reply. */
function recorder<T>(sent: T[], reply: () => Reply) {
  return async (r: Route) => {
    expect(r.request().method()).toBe("POST");
    expect(r.request().headers()["content-type"]).toBe("application/json");
    sent.push(r.request().postDataJSON());
    await reply()(r);
  };
}
/** A reply held until released. The client may have moved on by then. */
function held(json: unknown) {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => (release = resolve));
  const reply: Reply = async (r) => {
    await gate;
    await r.fulfill({ json }).catch(() => {});
  };
  return { reply, release };
}
/** Serves the policy list from a mutable value and counts reads. */
function listing(state: { list: unknown; reads: number }) {
  return (r: Route) => {
    state.reads++;
    return r.fulfill({ json: state.list });
  };
}
async function preview(page: Page, ref = "main") {
  if ((await summary(page).getAttribute("aria-expanded")) !== "true") await summary(page).click();
  await pathField(page).fill(ci);
  await refField(page).fill(ref);
  await button(page, "Validate").click();
  await expect(page.locator(".preview-report")).toBeVisible();
}
function expectBody(body: Body, version: string) {
  expect(Object.keys(body)).toEqual(["path", "ref", "version", "request_id"]);
  expect(body).toMatchObject({ path: ci, ref: sha, version });
  expect(body.request_id).toMatch(uuid);
}
const disabledPreview = {
  ...a.preview,
  current_policy: {
    ...a.preview.current_policy,
    id: 14,
    version: 4,
    enabled: false,
    approval_fingerprint: a.preview.approval_fingerprint,
    matches_active_approval: false,
  },
};
const matchedPreview = {
  ...a.preview,
  current_policy: {
    ...a.preview.current_policy,
    approval_fingerprint: a.preview.approval_fingerprint,
    matches_active_approval: true,
  },
};
const policy13 = {
  [api + "/13"]: mock(a.approved),
  [api + "/13/history"]: mock({ items: [a.approved], next: null }),
};

test("a first approval opens and cancels by keyboard without writing, then sends one exact request", async ({
  page,
}) => {
  const validations: unknown[] = [];
  const approvals: Body[] = [];
  const state = { list: a.policies_empty as unknown, reads: 0 };
  const receipt = {
    ...a.approved,
    id: 1,
    version: 1,
    approval_fingerprint: a.preview_initial.approval_fingerprint,
  };
  await open(page, api, {
    [api]: listing(state),
    [validate]: recorder(validations, () => mock(a.preview_initial)),
    [approve]: recorder(approvals, () => mock(receipt)),
  });
  await preview(page, sha);
  await expect(offer(page)).toBeVisible();
  // Opening and cancelling the confirmation send nothing.
  await offer(page).focus();
  await page.keyboard.press("Enter");
  const panel = page.locator(".approval-confirm");
  await expect(panel.getByRole("heading", { name: "Approve this commit?" })).toBeVisible();
  await expect(button(page, "Cancel")).toBeFocused();
  await expect(panel).toContainText(ci);
  await expect(panel).toContainText(sha);
  await expect(panel).toContainText("0, no policy yet");
  await expect(panel).toContainText("Version 1, enabled");
  await expect(panel).toContainText("first approval for this path");
  await expect(panel).toContainText("starts no run");
  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);
  await expect(offer(page)).toBeFocused();
  await page.keyboard.press("Enter");
  await button(page, "Cancel").press("Enter");
  await expect(offer(page)).toBeFocused();
  // Enter in a preview field validates again; it never approves.
  await offer(page).click();
  await refField(page).press("Enter");
  await expect(page.locator(".approval-confirm")).toHaveCount(0);
  await expect(offer(page)).toBeVisible();
  await page.waitForTimeout(150);
  expect(approvals).toEqual([]);
  expect(validations).toHaveLength(2);

  const reads = state.reads;
  state.list = { items: [{ ...(({ pins: _, ...rest }) => rest)(receipt) }] };
  await offer(page).click();
  await confirm(page).focus();
  await page.keyboard.press("Enter");
  await expect(status(page).getByRole("heading")).toHaveText("Approval recorded");
  await expect(status(page)).toBeFocused();
  expect(approvals).toHaveLength(1);
  expectBody(approvals[0]!, "0");
  await expect(status(page).getByRole("link", { name: "Version 1 · Policy #1" })).toHaveAttribute(
    "href",
    api + "/1",
  );
  await expect(status(page)).toContainText("No run was started");
  await expect(page.locator(".preview-report")).toContainText("Policy at preview");
  await expect(page.locator(".preview-report")).not.toContainText("The current version is 0");
  await expect(status(page)).not.toContainText("differs from the preview");
  await expect(page.getByRole("article")).toContainText("Version 1 · Policy #1");
  expect(state.reads).toBeGreaterThan(reads);
  await expect(page.locator("body")).not.toContainText(approvals[0]!.request_id);
  await capture(page, "actions-approve-initial");
  // The receipt stays until the owner moves on, then a new preview is required.
  await button(page, "Done").click();
  await expect(status(page)).toHaveCount(0);
  await expect(page.locator(".preview-report")).toHaveCount(0);
  await expect(pathField(page)).toHaveValue(ci);
  await page.waitForTimeout(150);
  expect(approvals).toHaveLength(1);
});

test("a replacement approves the reviewed commit, not the branch, and refreshes the list", async ({
  page,
}) => {
  const approvals: Body[] = [];
  const state = { list: a.policies as unknown, reads: 0 };
  await open(page, api, {
    [api]: listing(state),
    [validate]: mock(a.preview),
    [approve]: recorder(approvals, () => mock(a.approved)),
    ...policy13,
  });
  await preview(page, "main");
  await expect(page.locator(".preview-report")).toContainText("does not match this preview");
  await offer(page).click();
  const panel = page.locator(".approval-confirm");
  await expect(panel).toContainText("Version 2 · Policy #12 (approved)");
  await expect(panel).toContainText("Version 3, enabled");
  await expect(panel).toContainText("replaces policy #12");
  await expect(panel).toContainText("even if the branch has moved");
  await capture(page, "actions-approve-confirm");
  const { pins: _, ...summary13 } = a.approved;
  state.list = { items: [summary13] };
  await confirm(page).click();
  await expect(status(page)).toContainText("Version 3 · Policy #13");
  await expect(page.locator(".preview-report")).not.toContainText(
    "The active approval does not match",
  );
  await expect(page.locator(".preview-report")).toContainText("Changes at preview");
  expect(approvals).toHaveLength(1);
  expectBody(approvals[0]!, "2");
  await expect(page.getByRole("article")).toContainText("Version 3 · Policy #13");
  await status(page).getByRole("link", { name: "Version 3 · Policy #13" }).click();
  await expect(page).toHaveURL(api + "/13");
});

test("a changed fingerprint is a recorded approval with both fingerprints and a revision link", async ({
  page,
}) => {
  const moved = { ...a.approved, approval_fingerprint: "e".repeat(64) };
  await open(page, api, {
    [api]: mock(a.policies),
    [validate]: mock(a.preview),
    [approve]: mock(moved),
    ...policy13,
  });
  await preview(page);
  await offer(page).click();
  await confirm(page).click();
  const shown = status(page);
  await expect(shown.getByRole("heading")).toHaveText("Approval recorded");
  await expect(shown).toContainText("The recorded fingerprint differs from the preview.");
  await expect(shown).toContainText("e".repeat(64));
  await expect(shown).toContainText(a.preview.approval_fingerprint);
  await expect(shown.getByRole("alert")).toHaveCount(0);
  await expect(shown).not.toContainText(/failed|not recorded|unknown/i);
  await capture(page, "actions-approve-changed");
  await shown.getByRole("link", { name: "Review the recorded pins" }).click();
  await expect(page).toHaveURL(api + "/13");
});

test("a disabled policy can be approved again and a matching one links the existing approval", async ({
  page,
}) => {
  const approvals: Body[] = [];
  let reply: unknown = disabledPreview;
  await open(page, api, {
    [api]: mock(a.policies),
    [validate]: (r) => r.fulfill({ json: reply }),
    [approve]: recorder(approvals, () => mock({ ...a.approved, id: 15, version: 5 })),
    [api + "/12"]: mock(a.policy),
    [api + "/12/history"]: mock({ items: [a.policy], next: null }),
  });
  await preview(page);
  await offer(page).click();
  await expect(page.locator(".approval-confirm")).toContainText("(disabled)");
  await expect(page.locator(".approval-confirm")).toContainText("enables the path again");
  await confirm(page).click();
  await expect(status(page)).toContainText("Version 5 · Policy #15");
  expectBody(approvals[0]!, "4");

  reply = matchedPreview;
  await button(page, "Done").click();
  await button(page, "Validate").click();
  await expect(page.locator(".preview-report")).toContainText("Already approved.");
  await expect(offer(page)).toHaveCount(0);
  reply = a.preview_invalid;
  await pathField(page).fill(a.preview_invalid.path);
  await button(page, "Validate").click();
  await expect(page.locator(".preview-report")).toContainText("Only a valid workflow");
  await expect(offer(page)).toHaveCount(0);
  reply = matchedPreview;
  await pathField(page).fill(ci);
  await button(page, "Validate").click();
  await page.locator(".approval-matched").getByRole("link").click();
  await expect(page).toHaveURL(api + "/12");
  expect(approvals).toHaveLength(1);
});

test("a lost reply locks the draft and retries only on request with the identical body", async ({
  page,
}) => {
  const approvals: Body[] = [];
  let reply: Reply = (r) => r.abort("failed");
  await open(page, api, {
    [api]: mock(a.policies),
    [validate]: mock(a.preview),
    [approve]: recorder(approvals, () => reply),
  });
  await preview(page);
  await offer(page).click();
  await confirm(page).click();
  const shown = status(page);
  await expect(shown.getByRole("heading")).toHaveText("Approval result unknown");
  await expect(shown.getByRole("alert")).toContainText("may or may not have been recorded");
  const id = approvals[0]!.request_id;
  await expect(shown).toContainText(id);
  await page.waitForTimeout(300);
  expect(approvals).toHaveLength(1);
  // Nothing can change the draft or start another approval while the outcome is unknown.
  await expect(pathField(page)).toHaveAttribute("readonly", "");
  await expect(refField(page)).toHaveAttribute("readonly", "");
  await expect(button(page, "Validate")).toHaveAttribute("aria-disabled", "true");
  await expect(summary(page)).toHaveAttribute("aria-disabled", "true");
  await refField(page).press("End");
  await page.keyboard.type("x");
  await refField(page).press("Enter");
  await summary(page).click({ force: true });
  await expect(refField(page)).toHaveValue("main");
  await expect(offer(page)).toHaveCount(0);
  await capture(page, "actions-approve-uncertain");

  // A malformed reply also keeps the same request.
  reply = mock({ ...a.approved, version: 2 });
  await button(page, "Retry approval").click();
  await expect(shown.getByRole("alert")).toContainText("did not confirm this approval");
  await expect(shown).toContainText(id);
  reply = (r) => failure(r, 502, "bad_gateway");
  await button(page, "Retry approval").click();
  await expect(shown.getByRole("alert")).toContainText("may or may not have been recorded");
  reply = mock(a.approved);
  await button(page, "Retry approval").click();
  await expect(shown.getByRole("heading")).toHaveText("Approval recorded");
  expect(approvals).toHaveLength(4);
  for (const body of approvals) expect(JSON.stringify(body)).toBe(JSON.stringify(approvals[0]));
  await expect(page.locator("body")).not.toContainText(id);
  await expect(pathField(page)).not.toHaveAttribute("readonly", "");
});

test("a failed list refresh cannot hide the owner's retry or the recorded receipt", async ({
  page,
}) => {
  const approvals: Body[] = [];
  let unavailable = false;
  await open(page, api, {
    [api]: (r) =>
      unavailable
        ? r.fulfill({ status: 503, json: { code: "service_unavailable", detail: "List offline" } })
        : mock(a.policies)(r),
    [validate]: mock(a.preview),
    [approve]: recorder(approvals, () =>
      approvals.length === 1 ? (r) => r.abort("failed") : mock(a.approved),
    ),
  });
  await preview(page);
  await offer(page).click();
  await confirm(page).click();
  await expect(button(page, "Retry approval")).toBeVisible();
  unavailable = true;
  await button(page, "Refresh policies").click();
  await expect(page.getByText("List offline")).toBeVisible();
  await expect(status(page)).toContainText(approvals[0]!.request_id);
  await button(page, "Retry approval").click();
  await expect(status(page).getByRole("heading")).toHaveText("Approval recorded");
  await expect(page.getByText("List offline")).toBeVisible();
  await expect(status(page)).toContainText("Version 3 · Policy #13");
  await expect(status(page)).not.toContainText("list was refreshed");
  expect(approvals).toEqual([approvals[0], approvals[0]]);
});

test("mismatched receipts never count as success", async ({ page }) => {
  const approvals: Body[] = [];
  let reply: unknown;
  await open(page, api, {
    [api]: mock(a.policies),
    [validate]: mock(a.preview),
    [approve]: recorder(approvals, () => mock(reply)),
  });
  await preview(page);
  await offer(page).click();
  const bad = [
    a.disabled,
    { ...a.approved, path: ".github/workflows/other.yml" },
    { ...a.approved, source_commit: "6".repeat(40) },
    { ...a.approved, author: "someone" },
    { ...a.approved, id: 12 },
    { ...a.approved, executable: true },
    (({ pins: _, ...rest }) => rest)(a.approved),
  ];
  for (const [index, value] of bad.entries()) {
    reply = value;
    await (index ? button(page, "Retry approval") : confirm(page)).click();
    await expect(status(page).getByRole("heading")).toHaveText("Approval result unknown");
    await expect(status(page)).not.toContainText("Approval recorded");
  }
  expect(new Set(approvals.map((body) => JSON.stringify(body))).size).toBe(1);
  expect(approvals).toHaveLength(bad.length);
});

test("definitive refusals explain the next step, drop the request ID and require a new preview", async ({
  page,
}) => {
  const approvals: Body[] = [];
  const validations: unknown[] = [];
  let reply: Reply = (r) => r.fulfill({ status: 409, json: a.policy_changed });
  await open(page, api, {
    [api]: mock(a.policies),
    [validate]: recorder(validations, () => mock(a.preview)),
    [approve]: recorder(approvals, () => reply),
  });
  const cases: [Reply, string][] = [
    [(r) => r.fulfill({ status: 409, json: a.policy_changed }), "changed after the preview"],
    [
      (r) => r.fulfill({ status: 400, json: a.approve_unsupported }),
      "found it unsupported: " + a.approve_unsupported.detail,
    ],
    [
      (r) => r.fulfill({ status: 409, json: a.request_id_conflict }),
      "already used this request ID",
    ],
    [(r) => failure(r, 404, "not_found"), "cannot approve Actions workflows"],
    [(r) => failure(r, 400, "invalid_input"), "refused the approval fields"],
  ];
  await preview(page);
  for (const [index, [next, text]] of cases.entries()) {
    reply = next;
    await offer(page).click();
    await confirm(page).click();
    const shown = status(page);
    await expect(shown.getByRole("heading")).toHaveText("Approval not recorded");
    await expect(shown.getByRole("alert")).toContainText(text);
    await expect(page.locator("body")).not.toContainText(approvals[index]!.request_id);
    await expect(button(page, "Retry approval")).toHaveCount(0);
    await expect(offer(page)).toHaveCount(0);
    await expect(pathField(page)).not.toHaveAttribute("readonly", "");
    if (!index) await capture(page, "actions-approve-stale");
    await button(page, "Validate again").click();
    await expect(status(page)).toHaveCount(0);
    await expect(offer(page)).toBeVisible();
    expect(validations).toHaveLength(index + 2);
  }
  expect(approvals).toHaveLength(cases.length);
  expect(new Set(approvals.map((body) => body.request_id)).size).toBe(cases.length);
});

test("a refused approval rechecks access and drops all approval state when ownership is gone", async ({
  page,
}) => {
  let current: unknown = f.repo;
  const approvals: Body[] = [];
  await open(page, api, {
    [repo]: (r) => r.fulfill({ json: current }),
    [api]: mock(a.policies),
    [validate]: mock(a.preview),
    [approve]: recorder(approvals, () => (r) => {
      current = writer;
      return failure(r, 403, "forbidden");
    }),
  });
  await preview(page);
  await offer(page).click();
  await confirm(page).click();
  await expect(page.getByRole("article")).toContainText("Policy #12");
  await expect(summary(page)).toHaveCount(0);
  await expect(status(page)).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText(a.preview.approval_fingerprint);
  expect(approvals).toHaveLength(1);
});

test("a pending approval survives a routine recheck, blocks duplicates and is hidden while checking", async ({
  page,
}) => {
  const approvals: Body[] = [];
  const slow = held(a.approved);
  let checks = 0;
  let gate: Promise<void> | undefined;
  await open(page, api, {
    [repo]: async (r) => {
      checks++;
      if (gate) await gate;
      await r.fulfill({ json: f.repo }).catch(() => {});
    },
    [api]: mock(a.policies),
    [validate]: mock(a.preview),
    [approve]: recorder(approvals, () => slow.reply),
  });
  await preview(page);
  await offer(page).click();
  await confirm(page).click();
  await expect(status(page).getByRole("heading")).toHaveText("Approving workflow");
  await expect(confirm(page)).toHaveCount(0);
  await expect(button(page, "Validate")).toHaveAttribute("aria-disabled", "true");
  await refField(page).press("Enter");
  // Hold the permission check so the hidden state is observable.
  let resume!: () => void;
  gate = new Promise((resolve) => (resume = resolve));
  const before = checks;
  await button(page, "Refresh policies").click();
  await expect(page.getByText("Checking permissions…")).toBeVisible();
  await expect(summary(page)).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText(a.preview.approval_fingerprint);
  resume();
  gate = undefined;
  await expect(status(page).getByRole("heading")).toHaveText("Approving workflow");
  expect(checks).toBeGreaterThan(before);
  slow.release();
  await expect(status(page).getByRole("heading")).toHaveText("Approval recorded");
  await page.waitForTimeout(200);
  expect(approvals).toHaveLength(1);
});

test("leaving with a pending approval asks first, and a late reply after leaving is discarded", async ({
  page,
}) => {
  const approvals: Body[] = [];
  const slow = held(a.approved);
  await open(page, api, {
    [api]: mock(a.policies),
    [validate]: mock(a.preview),
    [approve]: recorder(approvals, () => slow.reply),
    [api + "/12"]: mock(a.policy),
    [api + "/12/history"]: mock({ items: [a.policy], next: null }),
  });
  await preview(page);
  await offer(page).click();
  await confirm(page).click();
  await expect(status(page).getByRole("heading")).toHaveText("Approving workflow");
  const link = page.getByRole("article").getByRole("link", { name: ci });
  await link.click();
  const guard = page.getByRole("alert").filter({ hasText: "Leaving discards this approval" });
  await expect(guard).toBeFocused();
  await expect(page).toHaveURL(api);
  await guard.getByRole("button", { name: "Stay" }).click();
  await expect(status(page).getByRole("heading")).toHaveText("Approving workflow");
  await link.click();
  await guard.getByRole("button", { name: "Leave page" }).click();
  await expect(page).toHaveURL(api + "/12");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(ci);
  await expect(guard).toHaveCount(0);
  slow.release();
  await page.goBack();
  await expect(page.getByRole("article")).toBeVisible();
  await page.waitForTimeout(300);
  await expect(status(page)).toHaveCount(0);
  await expect(page.locator(".preview-report")).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText(approvals[0]!.request_id);
  expect(approvals).toHaveLength(1);
});

test("losing ownership disposes of an unknown result and its request ID, and regained ownership starts clean", async ({
  page,
}) => {
  let current: unknown = f.repo;
  const approvals: Body[] = [];
  await open(page, api, {
    [repo]: (r) => r.fulfill({ json: current }),
    [api]: mock(a.policies),
    [validate]: mock(a.preview),
    [approve]: recorder(approvals, () => (r) => r.abort("failed")),
    [api + "/12"]: mock(a.policy),
    [api + "/12/history"]: mock({ items: [a.policy], next: null }),
  });
  await preview(page);
  await offer(page).click();
  await confirm(page).click();
  const id = approvals[0]!.request_id;
  await expect(status(page)).toContainText(id);
  current = writer;
  await button(page, "Refresh policies").click();
  await expect(page.getByRole("article")).toContainText("Policy #12");
  await expect(summary(page)).toHaveCount(0);
  current = f.repo;
  await button(page, "Refresh policies").click();
  await expect(summary(page)).toBeVisible();
  await expect(page.locator("body")).not.toContainText(id);
  await expect(status(page)).toHaveCount(0);
  // The guard went with the state, so leaving needs no confirmation.
  await page.getByRole("article").getByRole("link", { name: ci }).click();
  await expect(page).toHaveURL(api + "/12");
  expect(approvals).toHaveLength(1);
});

test("a pending approval whose owner is replaced ignores the late reply", async ({ page }) => {
  let current: unknown = f.repo;
  const approvals: Body[] = [];
  const slow = held(a.approved);
  await open(page, api, {
    [repo]: (r) => r.fulfill({ json: current }),
    [api]: mock(a.policies),
    [validate]: mock(a.preview),
    [approve]: recorder(approvals, () => slow.reply),
  });
  await preview(page);
  await offer(page).click();
  await confirm(page).click();
  await expect(status(page).getByRole("heading")).toHaveText("Approving workflow");
  current = writer;
  await button(page, "Refresh policies").click();
  await expect(summary(page)).toHaveCount(0);
  slow.release();
  await page.waitForTimeout(300);
  current = f.repo;
  await button(page, "Refresh policies").click();
  await expect(summary(page)).toBeVisible();
  await expect(status(page)).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText("Approval recorded");
  expect(approvals).toHaveLength(1);
});

test("the confirmation and receipts fit at 320px and desktop in light and dark", async ({
  page,
}) => {
  const long = ".github/workflows/" + "release-and-deploy-".repeat(11) + "final.yml";
  const wide = {
    ...a.preview,
    path: long,
    jobs: a.preview.jobs.map((job) => ({ ...job, file: long })),
    files: a.preview.files.map((file) => (file.file === ci ? { ...file, file: long } : file)),
  };
  const receipt = { ...a.approved, path: long, approval_fingerprint: "e".repeat(64) };
  receipt.files = receipt.files.map((file) => (file.file === ci ? { ...file, file: long } : file));
  await open(page, api, {
    [api]: mock(a.policies),
    [validate]: mock(wide),
    [approve]: mock(receipt),
  });
  await summary(page).click();
  await pathField(page).fill(long);
  await refField(page).fill("refs/heads/" + "feature-".repeat(20) + "x");
  await button(page, "Validate").click();
  await offer(page).click();
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.setViewportSize({ width: 320, height: 780 });
    await fits(page);
    const box = await confirm(page).boundingBox();
    expect(box!.x + box!.width).toBeLessThanOrEqual(320);
    await capture(page, "actions-approve-confirm-phone-" + scheme);
    await page.setViewportSize({ width: 1280, height: 820 });
    await fits(page);
  }
  await confirm(page).click();
  await expect(status(page)).toContainText("differs from the preview");
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.setViewportSize({ width: 320, height: 780 });
    await fits(page);
    const done = await button(page, "Done").boundingBox();
    expect(done!.x + done!.width).toBeLessThanOrEqual(320);
    await capture(page, "actions-approve-receipt-phone-" + scheme);
    await page.setViewportSize({ width: 1280, height: 820 });
    await fits(page);
    await capture(page, "actions-approve-receipt-desktop-" + scheme);
  }
});
