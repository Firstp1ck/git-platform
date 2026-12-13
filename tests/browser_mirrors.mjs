import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";

const { chromium, expect } = createRequire(
  new URL("../frontend/package.json", import.meta.url),
)("@playwright/test");
const { url, password, screenshots, legacy } = JSON.parse(
  readFileSync(0, "utf8"),
);
const browser = await chromium.launch({ headless: true });
try {
  const page = await browser.newPage({
    viewport: { width: 1280, height: 900 },
  });
  const errors = [];
  page.setDefaultTimeout(8000);
  page.on("pageerror", (error) => errors.push(error.name));
  await page.route("**/*", (route) => {
    if (new URL(route.request().url()).origin === url) return route.continue();
    errors.push("Attempt to contact another server");
    return route.abort();
  });
  await page.goto(url + "/login");
  await page.getByLabel("Username").fill("alice");
  await page.getByLabel("Password").fill(password);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(url + "/");
  const settings = url + "/repos/1/settings";
  await page.goto(settings);
  await page.getByRole("link", { name: "Mirrors", exact: true }).click();
  await expect(page).toHaveURL(settings + "?tab=mirrors");
  if (legacy) {
    await expect(
      page
        .getByText(/mirrors?.*(unavailable|support)|support.*mirror/i)
        .first(),
    ).toBeVisible();
    await page.getByRole("link", { name: "Integrations", exact: true }).click();
    await expect(
      page.getByRole("heading", { name: "Integrations", exact: true }),
    ).toBeVisible();
  } else {
    const remote = page
      .getByText("https://git.example.org/org/relay.git", { exact: true })
      .first();
    await expect(remote).toBeVisible();
    await expect(
      page.getByText(/queued|waiting for.*preview/i).first(),
    ).toBeVisible();
    for (const width of [1280, 320]) {
      await page.setViewportSize({ width, height: 900 });
      await page.evaluate(() => document.fonts.ready);
      await remote.scrollIntoViewIfNeeded();
      assert(
        await page.evaluate(
          () => document.documentElement.scrollWidth <= innerWidth,
        ),
      );
      if (!screenshots) continue;
      const name = "mirror-" + width;
      await page.screenshot({ path: join(screenshots, name + ".png") });
      await remote.evaluate((node) => node.setAttribute("data-frame", ""));
      await page.screenshot({
        path: join(screenshots, name + "-framed.png"),
        style:
          "[data-frame] { outline: 2px solid #ce5500; outline-offset: 2px; }",
      });
      await remote.evaluate((node) => node.removeAttribute("data-frame"));
    }
    await page.getByRole("button", { name: /^Pause( mirror)?$/i }).click();
    await expect(page.getByText(/paused/i).first()).toBeVisible();
    await page.reload();
    await expect(page.getByText(/paused/i).first()).toBeVisible();
  }
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
