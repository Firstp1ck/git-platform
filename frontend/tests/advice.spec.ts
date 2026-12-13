import { expect, test, type Page, type Route } from "@playwright/test";
import sample from "../../docs/fixtures/advice.json" with { type: "json" };
import f from "../../docs/fixtures/responses.json" with { type: "json" };
import landing from "../../docs/fixtures/landing.json" with { type: "json" };
import integrations from "../../docs/fixtures/integrations.json" with { type: "json" };
import { capture, failure, fits, open, pull, repo } from "./fixtures";

const settings = repo + "/settings?tab=integrations";
const merge = pull + "?tab=merge";
const policy = repo + "/advice-policy";
const history = pull + "/advice";
const small = { width: 320, height: 780 };
const entry = sample.advice.items[0]!;
const mock = (json: unknown) => (r: Route) => r.fulfill({ json });
const admin = {
  [repo + "/integrations/hooks"]: mock(integrations.hooks),
  [repo + "/integrations/contribution-policy"]: mock(integrations.policy),
  [repo + "/integrations/deliveries"]: mock(integrations.deliveries),
};
const button = (page: Page, name: string) => page.getByRole("button", { name, exact: true });
const ask = (page: Page) => button(page, "Ask a review agent").press("Enter");
const reader = {
  ...f.repo,
  role: "reader",
  can_push: false,
  can_administer: false,
  can_collaborate: false,
};
const visitor = { ...reader, role: "visitor", visibility: "public" };

test("owner compares stale edits, explicitly clears obsolete routes and retries one lost receipt", async ({
  page,
}) => {
  const writes: Record<string, string>[] = [];
  await open(page, settings, {
    ...admin,
    [policy]: (r) => {
      if (r.request().method() === "GET")
        return r.fulfill({
          json:
            writes.length === 0
              ? sample.policy
              : writes.length === 1
                ? { version: 2, available: [], enabled: ["openai-api"] }
                : { version: 3, available: [], enabled: [] },
        });
      writes.push(r.request().postDataJSON());
      if (writes.length === 1) return failure(r, 409, "policy_changed");
      return writes.length === 2 ? r.abort() : r.fulfill({ json: { ok: true } });
    },
  });
  const save = button(page, "Save review routes");
  const api = page.getByLabel("OpenAI · Direct API");
  const tool = page.getByLabel(/Google · Antigravity/);
  await expect(api).toBeChecked();
  await expect(page.getByLabel("Anthropic · Direct API")).toBeDisabled();
  await tool.press("Space");
  await expect(save).toBeDisabled();
  await page.getByLabel("Confirm review routes for this repository").press("Space");
  await capture(page, "advice-settings");
  await save.press("Enter");
  await expect(page.getByText("Saved routes · Version 2")).toBeVisible();
  await expect(page.getByText(/Compare your edits/)).toBeVisible();
  await expect(tool).toBeChecked();
  await expect(save).toBeDisabled();
  await page.setViewportSize(small);
  await capture(page, "advice-settings-phone");
  await tool.uncheck();
  await expect(tool).toBeDisabled();
  await api.uncheck();
  await expect(save).toBeDisabled();
  await page.getByLabel("Confirm disabling all review routes").check();
  await save.click();
  await button(page, "Retry review routes").click();
  await expect(page.getByText("Saved routes · Version 3")).toBeVisible();
  await expect(page.getByText("None enabled")).toBeVisible();
  expect(writes).toEqual([
    {
      version: "1",
      routes: "google-antigravity,openai-api",
      request_id: expect.stringMatching(/^[0-9a-f-]{36}$/),
    },
    { version: "2", routes: "", request_id: expect.stringMatching(/^[0-9a-f-]{36}$/) },
    writes[1],
  ]);
  expect(writes[0]!.request_id).not.toBe(writes[1]!.request_id);
  await fits(page);
});

test("route denial preserves unrelated settings, failed drafts and owner confirmation boundaries", async ({
  page,
}) => {
  let allowed = true;
  let reads = 0;
  await open(page, settings, {
    ...admin,
    [repo]: (r) => r.fulfill({ json: allowed ? f.repo : reader }),
    [policy]: (r) => {
      if (r.request().method() === "POST") return failure(r, 403, "advice_disabled");
      reads++;
      return r.fulfill({ json: sample.policy });
    },
  });
  await page.getByLabel("Automated contributions").selectOption("allow");
  await page.getByLabel("OpenAI · Direct API").uncheck();
  await page.getByLabel("Confirm disabling all review routes").check();
  await button(page, "Save review routes").click();
  await expect(page.getByText(/Compare your edits/)).toBeVisible();
  await expect(page.getByLabel("Confirm disabling all review routes")).not.toBeChecked();
  await expect(page.getByLabel("Automated contributions")).toHaveValue("allow");
  expect(reads).toBeGreaterThan(1);
  await button(page, "Discard edits").click();
  await expect(page.getByLabel("OpenAI · Direct API")).toBeChecked();
  allowed = false;
  await button(page, "Refresh integrations").click();
  await expect(page.getByText(/Only the owner/)).toBeVisible();
  await expect(page.locator(".advice-settings")).toHaveCount(0);
});

test("six routes prepare only local commands and copy exact pins with a selectable fallback", async ({
  page,
}) => {
  const routes = [
    "anthropic-api",
    "anthropic-claude-code",
    "google-antigravity",
    "google-api",
    "openai-api",
    "openai-codex",
  ];
  const copies = () => page.evaluate(() => Reflect.get(window, "exampleCopies"));
  await page.addInitScript(() => {
    const writes: string[] = [];
    Reflect.set(window, "exampleCopies", writes);
    Object.defineProperty(navigator, "clipboard", {
      value: {
        async writeText(value: string) {
          writes.push(value);
          if (writes.length > 1) throw new Error("blocked");
        },
      },
    });
  });
  await open(page, merge, {
    [policy]: mock({ version: 1, available: routes, enabled: routes }),
    [history]: mock(sample.advice),
  });
  await ask(page);
  const prepare = button(page, "Prepare preview command");
  const copy = button(page, "Copy preview command");
  const model = page.getByLabel("Model ID");
  await model.fill("example-model");
  await expect(prepare).toBeDisabled();
  for (const value of routes) {
    await page.locator('input[value="' + value + '"]').press("Space");
    await expect(copy).toHaveCount(0);
    await expect(
      page.getByText(value.endsWith("-api") ? /may incur a charge/ : /Manual handoff/),
    ).toBeVisible();
    await prepare.press("Enter");
    await expect(page.locator(".advice-command code")).toContainText("--route '" + value + "'");
  }
  await page.evaluate(() => window.scrollTo(0, 0));
  await capture(page, "advice-review");
  await page.evaluate(() => {
    document.body.style.zoom = "200%";
  });
  await fits(page);
  await page.evaluate(() => {
    document.body.style.zoom = "";
  });
  await page.emulateMedia({ reducedMotion: "reduce" });
  await copy.press("Enter");
  const command =
    "env -u GIT_PLATFORM_HTTPS_ORIGIN GIT_PLATFORM_URL='http://127.0.0.1:8000' python3.13 cli/gp.py advice preview '7' '42' --route 'openai-codex' --model 'example-model' --version '1' --generation '2' --base-oid '3333333333333333333333333333333333333333' --head-oid '7777777777777777777777777777777777777777'";
  await expect(page.locator(".advice-command .copy [role=status]")).toHaveText("Copied");
  expect(await copies()).toEqual([command]);
  await model.fill("bad; model");
  await expect(copy).toHaveCount(0);
  await expect(prepare).toBeDisabled();
  await model.fill("example-model");
  await expect(copy).toHaveCount(0);
  await page.setViewportSize(small);
  await prepare.click();
  await copy.click();
  await expect(page.locator(".advice-command code")).toHaveText(command);
  await expect(page.getByText("Select the text and copy it manually.")).toBeVisible();
  await capture(page, "advice-review-phone");
  expect(await copies()).toEqual([command, command]);
  await ask(page);
  await expect(copy).toHaveCount(0);
});

test("read-only members page through plain text independently of decision history", async ({
  page,
}) => {
  const cursors: string[] = [];
  const body = "<button>Approve</button>\n" + "x".repeat(240);
  await page.setViewportSize(small);
  await open(page, merge, {
    [repo]: mock(reader),
    [policy]: mock({ ...sample.policy, available: [] }),
    [history]: (r, q) => {
      cursors.push(q.toString());
      return r.fulfill({
        json: q.has("before")
          ? {
              items: [
                {
                  ...entry,
                  id: 8,
                  generation: 1,
                  route: "google-antigravity",
                  body,
                  model: "M".repeat(100),
                },
              ],
              next: null,
            }
          : { ...sample.advice, next: 9 },
      });
    },
    [pull + "/reviews"]: mock(landing.reviews),
  });
  await ask(page);
  const panel = page.locator(".review-agents");
  await expect(panel.getByText("Current comparison")).toBeVisible();
  await expect(panel.getByLabel("Model ID")).toHaveCount(0);
  await button(page, "Show decision history").click();
  await button(page, "Older advice").press("Enter");
  await expect(panel.getByText("Historical")).toBeVisible();
  await expect(panel.getByText(/Google · Antigravity/)).toBeVisible();
  await expect(panel.locator(".review-body")).toHaveText(body);
  await expect(panel.getByRole("button", { name: "Approve" })).toHaveCount(0);
  await expect(page.getByText("Tests added.")).toBeVisible();
  await fits(page);
  await button(page, "Newest advice").press("Enter");
  await expect(panel.getByText(entry.body)).toBeVisible();
  expect(cursors).toEqual(["", "before=9", ""]);
});

test("visitors never request advice, and a lost membership removes advice and commands", async ({
  page,
}) => {
  let member = true;
  let privateReads = 0;
  await open(page, merge, {
    [repo]: (r) => r.fulfill({ json: member ? f.repo : visitor }),
    [policy]: (r) => {
      privateReads++;
      return r.fulfill({ json: sample.policy });
    },
    [history]: (r) => {
      privateReads++;
      return r.fulfill({ json: sample.advice });
    },
  });
  await ask(page);
  await page.getByLabel("OpenAI · Direct API").check();
  await page.getByLabel("Model ID").fill("sample");
  await button(page, "Prepare preview command").click();
  await expect(page.getByText(entry.body)).toBeVisible();
  await expect(button(page, "Copy preview command")).toBeVisible();
  member = false;
  await button(page, "Refresh review").click();
  await expect(page.getByText("visitor", { exact: true })).toBeVisible();
  await expect(page.locator(".review-agents")).toHaveCount(0);
  await expect(page.getByText(entry.body)).toHaveCount(0);
  const reads = privateReads;
  expect(reads).toBe(2);
  await page.reload();
  await expect(page.getByRole("heading", { name: "Review history" })).toBeVisible();
  await expect(button(page, "Ask a review agent")).toHaveCount(0);
  expect(privateReads).toBe(reads);
});

test("refresh, changed generations and disabled routes invalidate commands without losing a review", async ({
  page,
}) => {
  let generation = 2;
  let ready!: () => void;
  const gate = new Promise<void>((resolve) => (ready = resolve));
  let disabled = false;
  let attempts = 0;
  await open(page, merge, {
    [pull + "/review"]: async (r) => {
      if (generation === 3) await gate;
      return r.fulfill({ json: { ...landing.reviewer, generation } });
    },
    [policy]: (r) =>
      r.fulfill({
        json: disabled ? { ...sample.policy, available: ["google-antigravity"] } : sample.policy,
      }),
    [history]: (r) => {
      if (disabled && attempts++ === 0) return failure(r, 403, "advice_disabled");
      return r.fulfill({ json: sample.advice });
    },
  });
  await page.getByLabel("Review message").fill("Ordinary review draft");
  await ask(page);
  await page.getByLabel("OpenAI · Direct API").check();
  await page.getByLabel("Model ID").fill("example-model");
  await button(page, "Prepare preview command").click();
  await expect(button(page, "Copy preview command")).toBeVisible();
  generation = 3;
  await button(page, "Refresh review").click();
  try {
    await expect(page.getByText("Refreshing review…")).toBeVisible();
    await expect(page.getByLabel("Model ID")).toHaveCount(0);
    await expect(page.getByText("Current comparison")).toHaveCount(0);
    await expect(button(page, "Copy preview command")).toHaveCount(0);
  } finally {
    ready();
  }
  await expect(page.getByText(/comparison or generation changed/)).toBeVisible();
  await expect(page.getByText("Historical")).toBeVisible();
  await expect(page.getByLabel("Model ID")).toHaveCount(0);
  await button(page, "Refresh comparison").click();
  await expect(page.getByLabel("Model ID")).toHaveValue("");
  await expect(page.getByText("Historical")).toBeVisible();
  disabled = true;
  await button(page, "Refresh review").click();
  await expect.poll(() => attempts).toBeGreaterThan(1);
  await expect(page.getByText(/No review routes enabled/)).toBeVisible();
  await expect(page.getByLabel("Model ID")).toHaveCount(0);
  await expect(page.getByLabel("Review message")).toHaveValue("Ordinary review draft");
  await expect(button(page, "Submit decision")).toBeEnabled();
});

for (const [state, review] of Object.entries({
  closed: { ...landing.review, state: "closed" },
  merged: { ...landing.review, state: "merged" },
  missing: { ...landing.review, revision: null, blockers: ["comparison_unavailable"] },
  moved: { ...landing.review, revision: { ...landing.review.revision, head_oid: "a".repeat(40) } },
  empty: landing.review,
})) {
  test(
    state + " comparison keeps advice historical and hides command preparation",
    async ({ page }) => {
      await open(page, merge, {
        [pull + "/review"]: mock(review),
        [pull + "/files"]:
          state === "missing"
            ? (r) => failure(r, 409, "comparison_unavailable")
            : mock(state === "empty" ? { ...f.files, files: [] } : f.files),
        [policy]: mock(sample.policy),
        [history]: mock(sample.advice),
      });
      await ask(page);
      await expect(page.getByText("Historical")).toBeVisible();
      await expect(page.getByText(entry.body)).toBeVisible();
      await expect(page.getByLabel("Model ID")).toHaveCount(0);
    },
  );
}

test("older hosts preserve subscriptions, contribution policy and human review", async ({
  page,
}) => {
  await open(page, settings, {
    ...admin,
    [policy]: (r) => failure(r, 404, "not_found"),
    [pull + "/review"]: mock(landing.reviewer),
  });
  await expect(page.getByText(/Review agents are unavailable/)).toBeVisible();
  await expect(page.getByLabel("Automated contributions")).toBeEnabled();
  await expect(page.getByRole("heading", { name: "Event subscriptions" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Delivery history" })).toBeVisible();
  await page.goto(merge);
  await ask(page);
  await expect(page.getByText(/Review agents are unavailable/)).toBeVisible();
  await expect(button(page, "Submit decision")).toBeEnabled();
  await expect(button(page, "Add to queue")).toBeEnabled();
});

test("reviewers see the page origin even when clone URLs point elsewhere", async ({ page }) => {
  await open(page, "https://git.example.org:8443" + merge, {
    [policy]: mock(sample.policy),
    [history]: mock({ items: [], next: null }),
  });
  await ask(page);
  await expect(page.getByText("No advice shared yet.")).toBeVisible();
  await page.getByLabel("OpenAI · Direct API").check();
  await page.getByLabel("Model ID").fill(entry.model);
  await button(page, "Prepare preview command").press("Enter");
  await expect(page.locator(".advice-command code")).toContainText(
    "env -u GIT_PLATFORM_URL GIT_PLATFORM_HTTPS_ORIGIN='https://git.example.org:8443'",
  );
});

test("HTTP localhost never silently switches to loopback", async ({ page }) => {
  await open(page, "http://localhost:8000" + merge, {
    [policy]: mock(sample.policy),
    [history]: mock(sample.advice),
  });
  await ask(page);
  await expect(page.getByText(/reopen this page/)).toBeVisible();
  await expect(page.getByLabel("Model ID")).toHaveCount(0);
  await expect(page.getByText(entry.body)).toBeVisible();
});

test("a persistent disabled policy gets one refresh and leaves integrations usable", async ({
  page,
}) => {
  let reads = 0;
  await open(page, settings, {
    ...admin,
    [policy]: (r) => {
      reads++;
      return failure(r, 403, "advice_disabled");
    },
  });
  await expect(page.getByText(/Check with the operator/)).toBeVisible();
  await expect(page.getByLabel("Automated contributions")).toBeEnabled();
  expect(reads).toBe(2);
});
