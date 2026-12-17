import { expect, test, type Page, type Route } from "@playwright/test";
import a from "../../wiki/fixtures/actions.json" with { type: "json" };
import f from "../../wiki/fixtures/responses.json" with { type: "json" };
import { open, repo, capture, fits, failure } from "./fixtures";

const api = repo + "/actions";
const validate = api + "/validate";
const small = { width: 320, height: 780 };
const ci = ".github/workflows/ci.yml";
const mock = (json: unknown) => (r: Route) => r.fulfill({ json });
const button = (p: Page, name: string) => p.getByRole("button", { name, exact: true });
const summary = (p: Page) => button(p, "Preview workflow");
const pathField = (p: Page) => p.getByLabel("Workflow path");
const refField = (p: Page) => p.getByLabel("Branch, ref or commit");
const report = (p: Page) => p.locator(".preview-report");
const reader = {
  ...f.repo,
  role: "reader",
  can_push: false,
  can_administer: false,
};
const writer = {
  ...f.repo,
  role: "writer",
  can_push: true,
  can_administer: false,
};

type Reply = (r: Route, body: unknown) => Promise<void> | void;
/** Records every validation POST body and answers with the current reply. */
function validation(sent: unknown[], reply: () => Reply) {
  return async (r: Route) => {
    expect(r.request().method()).toBe("POST");
    expect(r.request().headers()["content-type"]).toBe("application/json");
    const body = r.request().postDataJSON();
    sent.push(body);
    await reply()(r, body);
  };
}
/** A reply held until released. The client may have aborted it by then. */
function held(json: unknown) {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => (release = resolve));
  const reply: Reply = async (r) => {
    await gate;
    await r.fulfill({ json }).catch(() => {});
  };
  return { reply, release };
}
async function fill(page: Page, path: string, ref: string) {
  await pathField(page).fill(path);
  await refField(page).fill(ref);
}

test("an owner opens the compact preview by keyboard and validates a first approval with one exact POST", async ({
  page,
}) => {
  const sent: unknown[] = [];
  await open(page, api, {
    [api]: mock(a.policies_empty),
    [validate]: validation(sent, () => mock(a.preview_initial)),
  });
  await expect(page.getByText("No Actions policies approved yet.")).toBeVisible();
  await expect(summary(page)).toBeVisible();
  await expect(pathField(page)).toBeHidden();
  await summary(page).focus();
  await page.keyboard.press("Enter");
  await expect(pathField(page)).toBeVisible();
  await page.waitForTimeout(100);
  expect(sent).toEqual([]);
  await pathField(page).focus();
  await page.keyboard.type(ci);
  await page.keyboard.press("Tab");
  await expect(refField(page)).toBeFocused();
  await page.keyboard.type("main");
  await page.keyboard.press("Enter");
  await expect(report(page)).toBeVisible();
  expect(sent).toEqual([{ path: ci, ref: "main" }]);
  expect(Object.keys(sent[0] as object)).toEqual(["path", "ref"]);
  const shown = report(page);
  await expect(shown.locator(".outcome").first()).toHaveText("Valid");
  await expect(shown.getByRole("heading", { level: 2 })).toHaveText(ci);
  await expect(shown).toContainText("None. The current version is 0.");
  await expect(shown).toContainText(a.preview_initial.source_commit);
  await expect(shown).toContainText(a.preview_initial.approval_fingerprint);
  await expect(shown).toContainText(a.preview_initial.graph_sha256);
  await expect(shown).toContainText("Changes from no policy");
  await expect(shown).toContainText("Action pins added · 2");
  await expect(shown).toContainText(a.preview_initial.files[0]!.tree_oid!);
  await expect(shown).toContainText(a.preview_initial.local_dependencies[0]!.content_tree_sha256!);
  await expect(shown).toContainText("ea165f8d65b6e75b540449e92b4886f43607fa02");
  await expect(shown).toContainText("No diagnostics.");
  await expect(shown.locator("dd").filter({ hasText: "contents" }).first()).toContainText("read");
  // M9g offers approval beside a valid report; disablement, dispatch and runs stay elsewhere.
  await expect(
    page.locator(".action-preview").getByRole("button", { name: /approve/i }),
  ).toHaveCount(1);
  await expect(button(page, "Approve workflow")).toHaveCount(1);
  await expect(
    page.locator(".action-preview").getByRole("button", { name: /disable|dispatch|run/i }),
  ).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText(/will run|can run|approved by this/i);
  await capture(page, "actions-preview-initial");
  // Nothing is sent again without an explicit request.
  await page.waitForTimeout(200);
  expect(sent).toHaveLength(1);
});

test("existing paths are suggested and a changed preview links the current revision", async ({
  page,
}) => {
  const sent: unknown[] = [];
  await open(page, api, {
    [api]: mock(a.policies),
    [api + "/12"]: mock(a.policy),
    [api + "/12/history"]: mock({ items: [a.policy], next: null }),
    [validate]: validation(sent, () => mock(a.preview)),
  });
  await expect(page.getByRole("article")).toContainText("Version 2 · Policy #12");
  await summary(page).click();
  const options = page.locator("#action-workflow-paths option");
  await expect(options).toHaveCount(1);
  await expect(options).toHaveAttribute("value", a.policies.items[0]!.path);
  await expect(pathField(page)).toHaveAttribute("list", "action-workflow-paths");
  await fill(page, a.policies.items[0]!.path, "5".repeat(40));
  await button(page, "Validate").click();
  const shown = report(page);
  await expect(shown).toContainText("The active approval does not match this preview.");
  await expect(shown).toContainText("Changes from the current policy");
  await expect(shown).toContainText("Files changed · 1");
  await expect(shown).toContainText("4".repeat(40));
  expect(sent).toEqual([{ path: ci, ref: "5".repeat(40) }]);
  await capture(page, "actions-preview-changed");
  await shown.getByRole("link", { name: "Version 2 · Policy #12" }).click();
  await expect(page).toHaveURL(api + "/12");
  await expect(page.getByText(a.policy.approval_fingerprint)).toBeVisible();
});

test("invalid and unsupported reports show diagnostics with their source locations", async ({
  page,
}) => {
  let reply: unknown = a.preview_invalid;
  await open(page, api, {
    [api]: mock(a.policies_empty),
    [validate]: (r) => r.fulfill({ json: reply }),
  });
  await summary(page).click();
  await fill(page, a.preview_invalid.path, "main");
  await button(page, "Validate").click();
  const shown = report(page);
  await expect(shown.locator(".outcome").first()).toHaveText("Invalid");
  await expect(shown).toContainText("Diagnostics · 1");
  await expect(shown).toContainText("local/action.yml:5:9");
  await expect(shown).toContainText("runs.main must stay inside the local action directory");
  await expect(shown).toContainText("action_entry_escape");
  await expect(shown).toContainText("actions.local-reference");
  await expect(shown).toContainText("node20");
  await capture(page, "actions-preview-invalid");
  reply = a.preview_unsupported;
  await fill(page, a.preview_unsupported.path, "main");
  await expect(report(page)).toHaveCount(0);
  await button(page, "Validate").click();
  await expect(shown.locator(".outcome").first()).toHaveText("Unsupported");
  await expect(shown).toContainText(".github/workflows/svc.yml:12:5");
  await expect(shown).toContainText("job.services");
  await expect(shown).toContainText("Jobs · 2");
});

test("malformed and mismatched replies show nothing and keep the fields for a fresh request", async ({
  page,
}) => {
  const sent: unknown[] = [];
  let reply: unknown = { ...a.preview, executable: true };
  await open(page, api, {
    [api]: mock(a.policies_empty),
    [validate]: validation(sent, () => mock(reply)),
  });
  await summary(page).click();
  await fill(page, ci, "5".repeat(40));
  for (const bad of [
    { ...a.preview, executable: true },
    { ...a.preview, path: ".github/workflows/other.yml" },
    { ...a.preview, source_commit: "6".repeat(40) },
    { ...a.preview, jobs: [{ ...a.preview.jobs[0], runs_on: [] }] },
  ]) {
    reply = bad;
    await button(page, "Validate").click();
    await expect(page.getByRole("alert")).toContainText("does not match this request");
    await expect(report(page)).toHaveCount(0);
    await expect(page.locator("body")).not.toContainText(a.preview.approval_fingerprint);
    await expect(pathField(page)).toHaveValue(ci);
    await expect(refField(page)).toHaveValue("5".repeat(40));
  }
  await expect(page.getByRole("alert")).not.toContainText(/uncertain|retry the same|request ID/i);
  reply = a.preview;
  await button(page, "Validate").click();
  await expect(report(page)).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);
  expect(sent).toHaveLength(5);
  expect(
    sent.every(
      (body) => JSON.stringify(body) === JSON.stringify({ path: ci, ref: "5".repeat(40) }),
    ),
  ).toBe(true);
});

test("server errors keep the list and fields, never retry by themselves and recover on request", async ({
  page,
}) => {
  const sent: unknown[] = [];
  let reply: Reply = (r) => failure(r, 503, "service_unavailable");
  await open(page, api, {
    [api]: mock(a.policies),
    [validate]: validation(sent, () => reply),
  });
  await summary(page).click();
  await fill(page, ci, "main");
  await button(page, "Validate").click();
  await expect(page.getByRole("alert")).toContainText("Rejected service_unavailable");
  await page.waitForTimeout(300);
  expect(sent).toHaveLength(1);
  await expect(page.getByRole("article")).toContainText("Version 2 · Policy #12");
  await expect(pathField(page)).toHaveValue(ci);
  await expect(refField(page)).toHaveValue("main");
  reply = (r) => r.fulfill({ status: 404, json: a.workflow_not_found });
  await fill(page, ".github/workflows/none.yml", "main");
  await expect(page.getByRole("alert")).toHaveCount(0);
  await button(page, "Validate").click();
  await expect(page.getByRole("alert")).toContainText(a.workflow_not_found.detail);
  reply = (r) => failure(r, 404, "not_found");
  await button(page, "Validate").click();
  await expect(page.getByRole("alert")).toContainText("cannot preview Actions workflows");
  await expect(page.getByRole("article")).toContainText("Version 2 · Policy #12");
  await expect(page.getByText(/unavailable on this server/)).toHaveCount(0);
  await expect(page.getByRole("link", { name: /native|automation workflow/i })).toHaveCount(0);
  reply = mock(a.preview);
  await fill(page, ci, "main");
  await button(page, "Validate").click();
  await expect(report(page)).toContainText(a.preview.approval_fingerprint);
  expect(sent).toHaveLength(4);
});

test("local checks refuse bad fields without sending anything", async ({ page }) => {
  const sent: unknown[] = [];
  await open(page, api, {
    [api]: mock(a.policies_empty),
    [validate]: validation(sent, () => mock(a.preview)),
  });
  await summary(page).click();
  await button(page, "Validate").click();
  await expect(page.getByRole("alert")).toContainText("Enter a workflow path");
  await fill(page, ".github/workflows/" + "é".repeat(117) + ".yml", "main");
  await button(page, "Validate").click();
  await expect(page.getByRole("alert")).toContainText("at most 255 bytes");
  await fill(page, ci, "bad..ref");
  await button(page, "Validate").click();
  await expect(page.getByRole("alert")).toContainText("Enter a branch name");
  await fill(page, ci, "");
  await button(page, "Validate").click();
  await expect(page.getByRole("alert")).toContainText("Enter a branch name");
  expect(sent).toEqual([]);
});

test("edits, closing and overlapping submissions never show a late or duplicate reply", async ({
  page,
}) => {
  const sent: unknown[] = [];
  let reply: Reply = mock(a.preview);
  await open(page, api, {
    [api]: mock(a.policies_empty),
    [validate]: validation(sent, () => reply),
  });
  await summary(page).click();
  await fill(page, ci, "main");
  // Repeated activation while a request is open sends one request.
  let slow = held(a.preview);
  reply = slow.reply;
  await button(page, "Validate").click();
  await expect(button(page, "Validating…")).toHaveAttribute("aria-disabled", "true");
  // The button stays focusable while busy; force the click past the aria-disabled check.
  await button(page, "Validating…").click({ force: true });
  await refField(page).press("Enter");
  await page.waitForTimeout(150);
  expect(sent).toHaveLength(1);
  slow.release();
  await expect(report(page)).toBeVisible();
  expect(sent).toHaveLength(1);

  // Editing either field drops the shown report.
  await pathField(page).press("End");
  await pathField(page).press("Backspace");
  await expect(report(page)).toHaveCount(0);
  await pathField(page).fill(ci);

  // An edit during a request discards its late reply.
  slow = held(a.preview);
  reply = slow.reply;
  await button(page, "Validate").click();
  await expect(page.getByText("Validating workflow…")).toBeVisible();
  await refField(page).fill("release");
  slow.release();
  await page.waitForTimeout(300);
  await expect(report(page)).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText(a.preview.approval_fingerprint);

  // A newer request wins even when the older reply arrives last.
  const older = held(a.preview);
  reply = older.reply;
  await fill(page, ci, "main");
  await button(page, "Validate").click();
  await refField(page).fill("5".repeat(40));
  reply = mock(a.preview);
  await button(page, "Validate").click();
  await expect(report(page)).toContainText("5".repeat(40));
  older.release();
  await page.waitForTimeout(300);
  await expect(report(page)).toHaveCount(1);
  await expect(report(page).locator("dd").first()).toHaveText("5".repeat(40));

  // Closing discards the report and any pending reply; the fields stay.
  await summary(page).press("Enter");
  await expect(pathField(page)).toBeHidden();
  await summary(page).press("Enter");
  await expect(report(page)).toHaveCount(0);
  await expect(pathField(page)).toHaveValue(ci);
  const closing = held(a.preview);
  reply = closing.reply;
  await button(page, "Validate").click();
  await summary(page).press("Enter");
  closing.release();
  await summary(page).press("Enter");
  await page.waitForTimeout(300);
  await expect(report(page)).toHaveCount(0);
  expect(sent.length).toBe(5);
});

test("leaving the list discards a pending preview", async ({ page }) => {
  const sent: unknown[] = [];
  const slow = held(a.preview);
  await open(page, api, {
    [api]: mock(a.policies),
    [api + "/12"]: mock(a.policy),
    [api + "/12/history"]: mock({ items: [a.policy], next: null }),
    [validate]: validation(sent, () => slow.reply),
  });
  await summary(page).click();
  await fill(page, ci, "main");
  await button(page, "Validate").click();
  await expect(page.getByText("Validating workflow…")).toBeVisible();
  await page.getByRole("article").getByRole("link", { name: ci }).click();
  await expect(page).toHaveURL(api + "/12");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(ci);
  await expect(summary(page)).toHaveCount(0);
  slow.release();
  await page.goBack();
  await expect(page.getByRole("article")).toBeVisible();
  await page.waitForTimeout(300);
  await expect(report(page)).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText(a.preview.approval_fingerprint);
  expect(sent).toHaveLength(1);
});

test("readers, writers and visitors see no preview and send no validation", async ({ page }) => {
  let current: unknown = reader;
  let posts = 0;
  await open(page, api, {
    [repo]: (r) => r.fulfill({ json: current }),
    [api]: mock(a.policies),
    [validate]: (r) => {
      posts++;
      return failure(r, 403, "forbidden");
    },
  });
  for (const role of [reader, writer]) {
    current = role;
    await page.goto(api);
    await expect(page.getByRole("article")).toContainText("Policy #12");
    await expect(summary(page)).toHaveCount(0);
    await expect(page.getByLabel("Workflow path")).toHaveCount(0);
  }
  current = {
    ...f.repo,
    visibility: "public",
    role: "visitor",
    can_push: false,
    can_administer: false,
    can_collaborate: false,
  };
  await page.goto(api);
  await expect(page.getByText("Only repository members can view Actions policies.")).toBeVisible();
  await expect(summary(page)).toHaveCount(0);
  expect(posts).toBe(0);
});

test("a refused preview rechecks access and removes the form when ownership is gone", async ({
  page,
}) => {
  const sent: unknown[] = [];
  let current: unknown = f.repo;
  await open(page, api, {
    [repo]: (r) => r.fulfill({ json: current }),
    [api]: mock(a.policies),
    [validate]: validation(sent, () => (r) => {
      current = writer;
      return failure(r, 403, "forbidden");
    }),
  });
  await summary(page).click();
  await fill(page, ci, "main");
  await button(page, "Validate").click();
  await expect(page.getByRole("article")).toContainText("Policy #12");
  await expect(summary(page)).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText(a.preview.approval_fingerprint);
  expect(sent).toHaveLength(1);
});

test("losing or failing an access check drops the report, and regained ownership starts clean", async ({
  page,
}) => {
  const sent: unknown[] = [];
  let current: unknown = f.repo;
  let offline = false;
  await open(page, api, {
    [repo]: (r) =>
      offline ? failure(r, 503, "service_unavailable") : r.fulfill({ json: current }),
    [api]: mock(a.policies),
    [validate]: validation(sent, () => mock(a.preview)),
  });
  await summary(page).click();
  await fill(page, ci, "main");
  await button(page, "Validate").click();
  await expect(report(page)).toBeVisible();

  // A failed refresh hides the form and report and sends nothing.
  offline = true;
  await button(page, "Refresh policies").click();
  await expect(page.getByText("Could not refresh permissions.")).toBeVisible();
  await expect(summary(page)).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText(a.preview.approval_fingerprint);
  offline = false;
  await page
    .getByRole("alert")
    .filter({ hasText: "Could not refresh" })
    .getByRole("button", { name: "Retry" })
    .click();
  // The recovered owner keeps the fields but must validate again.
  await expect(summary(page)).toBeVisible();
  await expect(pathField(page)).toHaveValue(ci);
  await expect(report(page)).toHaveCount(0);

  // A confirmed writer loses the form and the draft.
  current = reader;
  await button(page, "Refresh policies").click();
  await expect(page.getByRole("article")).toContainText("Policy #12");
  await expect(summary(page)).toHaveCount(0);
  current = f.repo;
  await button(page, "Refresh policies").click();
  await expect(summary(page)).toBeVisible();
  await expect(pathField(page)).toBeHidden();
  await summary(page).click();
  await expect(pathField(page)).toHaveValue("");
  expect(sent).toHaveLength(1);
});

test("long reports stay readable and selectable at 320px and desktop in light and dark", async ({
  page,
}) => {
  const long = ".github/workflows/" + "release-and-deploy-".repeat(11) + "final.yml";
  const ref = "refs/heads/" + "feature-".repeat(20) + "x";
  const wide = {
    ...a.preview_invalid,
    path: long,
    jobs: [
      {
        file: long,
        id: "build-" + "x".repeat(120),
        runs_on: ["self-hosted", "linux-" + "y".repeat(100), "linux-" + "y".repeat(100)],
        uses: null,
      },
    ],
    pins: [
      {
        ref: "owner/" + "z".repeat(150) + "@v1",
        commit: "a".repeat(40),
        content_sha256: "b".repeat(64),
      },
    ],
    diagnostics: [
      {
        ...a.preview_invalid.diagnostics[0],
        reason: "word ".repeat(80) + "q".repeat(200),
      },
    ],
    changed_pins: {
      ...a.preview_invalid.changed_pins,
      pins_added: ["owner/" + "z".repeat(150) + "@v1"],
    },
  };
  await open(page, api, {
    [api]: mock(a.policies_empty),
    [validate]: mock(wide),
  });
  await summary(page).click();
  await fill(page, long, ref);
  await button(page, "Validate").click();
  await expect(report(page)).toContainText("self-hosted, linux-" + "y".repeat(100) + ", linux-");
  const text = await report(page)
    .locator("dd")
    .first()
    .evaluate((node) => {
      const range = document.createRange();
      range.selectNodeContents(node);
      getSelection()!.removeAllRanges();
      getSelection()!.addRange(range);
      return getSelection()!.toString();
    });
  expect(text).toBe(ref);
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.setViewportSize(small);
    await fits(page);
    await expect(pathField(page)).toBeVisible();
    const box = await button(page, "Validate").boundingBox();
    expect(box!.x + box!.width).toBeLessThanOrEqual(320);
    await capture(page, "actions-preview-phone-" + scheme);
    await page.setViewportSize({ width: 1280, height: 820 });
    await fits(page);
    await capture(page, "actions-preview-desktop-" + scheme);
  }
});
