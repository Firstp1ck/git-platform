import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";

const { chromium, expect } = createRequire(
  new URL("../frontend/package.json", import.meta.url),
)("@playwright/test");
const { url, password, rid, number, topic, oid, screenshots, legacy } =
  JSON.parse(readFileSync(0, "utf8"));

const browser = await chromium.launch({ headless: true });
try {
  const page = await browser.newPage({
    viewport: { width: 1280, height: 900 },
  });
  page.setDefaultTimeout(8000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.name));
  await page.route("**/*", (route) => {
    if (new URL(route.request().url()).origin === url) return route.continue();
    errors.push("Unexpected external request");
    return route.abort();
  });
  async function capture(name, focus) {
    await page.evaluate(() => document.fonts.ready);
    assert(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
    );
    if (!screenshots) return;
    await focus.scrollIntoViewIfNeeded();
    await focus.evaluate((node) => node.setAttribute("data-frame", ""));
    await page.screenshot({ path: join(screenshots, name + ".png") });
    await page.screenshot({
      path: join(screenshots, name + "-framed.png"),
      style:
        "[data-frame] { outline: 2px solid #ce5500; outline-offset: 2px; }",
    });
    await focus.evaluate((node) => node.removeAttribute("data-frame"));
  }

  const root = url + "/repos/" + rid;
  const pull = root + "/pulls/" + number;
  await page.goto(url + "/login");
  await page.getByLabel("Username").fill(legacy ? "alice" : "bob");
  await page.getByLabel("Password").fill(password);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(url + "/");
  if (legacy) {
    await page.goto(pull);
    await page.getByRole("link", { name: /^Discussion \(/ }).click();
    await expect(
      page.getByText("Original review", { exact: true }),
    ).toBeVisible();
    await page.goto(root + "/discussions");
    await expect(
      page.getByText(/older|not available|unavailable|not support/i).first(),
    ).toBeVisible();
    await page.goto(root + "/pulls");
    await expect(
      page.getByRole("link", { name: /Old pull/ }).first(),
    ).toBeVisible();
  } else {
    await page.goto(root + "/discussions");
    await page.getByRole("link", { name: /Where are the checks/ }).click();
    await expect(page).toHaveURL(root + "/discussions/" + topic);
    const answer = page.getByText("Run scripts/check.sh.", { exact: true });
    await expect(answer).toBeVisible();
    await capture("answered-question", answer);
    await page.setViewportSize({ width: 320, height: 820 });
    await capture("answered-question-phone", answer);
    await page.getByRole("textbox", { name: "Reply" }).fill("The checks passed locally.");
    await page.getByRole("button", { name: "Post reply" }).click();
    await expect(page.getByText("The checks passed locally.", { exact: true })).toBeVisible();
    await page.goto(pull);
    const update = page.getByRole("button", {
      name: "Update from fork",
      exact: true,
    });
    await expect(update).toBeVisible();
    await expect(page.locator("body")).toContainText(oid);
    await capture("fork-update-phone", update);
    await page.setViewportSize({ width: 1280, height: 900 });
    await capture("fork-update", update);
    await update.click();
    const confirm = page.getByRole("checkbox", {
      name: "Publish this commit and all reachable history",
    });
    const submit = page.getByRole("button", { name: "Publish revision", exact: true });
    await expect(confirm).toBeVisible();
    await expect(submit).toBeDisabled();
    await confirm.check();
    await expect(submit).toBeEnabled();
    await confirm.uncheck();
    await page.getByRole("button", { name: "Cancel update" }).click();
    await expect(update).toBeFocused();
  }
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
