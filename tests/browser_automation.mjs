import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";

const { chromium, expect } = createRequire(
  new URL("../frontend/package.json", import.meta.url),
)("@playwright/test");
const { url, rid, number, run, completed, cookies, screenshots } = JSON.parse(
  readFileSync(0, "utf8"),
);
const root = url + "/repos/" + rid;
const browser = await chromium.launch({ headless: true });
try {
  const page = await browser.newPage({
    viewport: { width: 1280, height: 900 },
  });
  page.setDefaultTimeout(8000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.name));
  const button = (name) => page.getByRole("button", { name, exact: true });
  const link = (name) => page.getByRole("link", { name, exact: true });
  async function capture(name) {
    await page.evaluate(() => document.fonts.ready);
    assert(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
      name,
    );
    if (screenshots) {
      await page.screenshot({
        path: join(screenshots, name + ".png"),
        fullPage: true,
      });
      const focus =
        name === "automation-run-phone"
          ? ".automation section.panel:last-of-type"
          : "section.panel:has(textarea.definition)";
      assert.equal(await page.locator(focus).count(), 1);
      await page.screenshot({
        path: join(screenshots, name + "-framed.png"),
        fullPage: true,
        style: `${focus} { outline: 2px solid #ce5500; outline-offset: 2px; }`,
      });
    }
  }
  await page.context().addCookies(cookies);
  await page.goto(root + "/pulls/" + number + "?tab=merge");
  await expect(page.locator(".runner-checks")).toContainText(
    completed ? "success" : "waiting",
  );
  await link("Run #" + run).press("Enter");
  await page.setViewportSize({ width: 320, height: 800 });
  if (completed) {
    await button("Verify download").click();
    await expect(link("Download check")).toHaveAttribute("href", /^blob:/);
    await button("Dismiss").click();
    await page.getByLabel("Search log").fill("checked topic");
    const line = link("unit line 1");
    await line.press("Enter");
    await expect(line).toBeFocused();
    assert(page.url().endsWith("#step-unit-L1"));
    assert(!page.url().includes("checked"));
  } else {
    await expect(page.getByText(/Log pending/)).toBeVisible();
  }
  await capture("automation-run-phone");
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.goto(root + "/settings?tab=automation");
  await page.getByLabel("Workflow name").fill("browser");
  await page.getByLabel("Definition (JSON)").fill(
    JSON.stringify(
      {
        branch: "main",
        triggers: ["manual"],
        interval: 0,
        steps: [{ name: "check", argv: ["/usr/bin/true"], seconds: 5 }],
      },
      null,
      2,
    ),
  );
  await button("Validate workflow").click();
  await expect(button("Publish workflow")).toBeEnabled();
  await capture("automation-settings");
  await button("Publish workflow").click();
  await expect(page.getByText(/Published browser/)).toBeVisible();
  await page.goto(root + "/runs");
  const choices = page.getByLabel("Manual workflow");
  const revision = await choices
    .locator("option")
    .filter({ hasText: "browser" })
    .getAttribute("value");
  await choices.selectOption(revision);
  await page.getByLabel(/Confirm browser/).check();
  const writes = [];
  await page.route(
    "**/automation/workflows/" + revision + "/dispatch",
    async (route) => {
      const response = await route.fetch();
      assert.equal(response.status(), 200);
      writes.push({
        payload: route.request().postDataJSON(),
        receipt: await response.json(),
      });
      if (writes.length === 1) await route.abort();
      else await route.fulfill({ response });
    },
  );
  await button("Run workflow").click();
  await button("Retry dispatch").click();
  await expect(page.getByText(/Run admitted/)).toBeVisible();
  assert.equal(writes.length, 2);
  assert(writes[0].payload.request_id);
  assert.deepEqual(writes[0], writes[1]);
  const id = writes[0].receipt.id;
  await link("View run #" + id).click();
  await page.getByLabel("Confirm cancel of attempt #" + id).check();
  await button("Cancel run").click();
  await expect(page.getByText(/Cancellation requested/)).toBeVisible();
  assert.deepEqual(errors, []);
  process.stdout.write(String(id));
} finally {
  await browser.close();
}
