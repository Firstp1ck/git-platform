import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";

const { chromium, expect } = createRequire(
  new URL("../frontend/package.json", import.meta.url),
)("@playwright/test");
const { url, rid, number, cookies, historical, screenshots } = JSON.parse(
  readFileSync(0, "utf8"),
);
const browser = await chromium.launch({ headless: true });
try {
  const page = await browser.newPage({
    viewport: { width: historical ? 1280 : 320, height: 900 },
  });
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.name));
  page.setDefaultTimeout(8000);
  await page.context().addCookies(cookies);
  await page.route("**/*", (route) => {
    const target = new URL(route.request().url());
    if (target.origin === url && !target.pathname.endsWith("/advice-preview"))
      return route.continue();
    errors.push("Unexpected browser request");
    return route.abort();
  });
  await page.goto(url + "/repos/" + rid + "/pulls/" + number + "?tab=merge");
  const toggle = page.getByRole("button", {
    name: "Ask a review agent",
    exact: true,
  });
  await toggle.press("Enter");
  const answer = page.getByText("Approved by agent. Tests passed.", {
    exact: true,
  });
  await expect(answer).toBeVisible();
  const command = page.locator(".advice-command code");
  if (historical) {
    await expect(page.getByText("Historical", { exact: true })).toHaveCount(2);
    await expect(page.getByLabel("Model ID")).toHaveCount(0);
    await expect(command).toHaveCount(0);
  } else {
    await expect(
      page.getByText("Current comparison", { exact: true }),
    ).toHaveCount(2);
    await page.getByRole("radio", { name: /OpenAI · Codex/ }).press("Space");
    await page.getByLabel("Model ID").fill("example-model");
    await page
      .getByRole("button", { name: "Prepare preview command" })
      .press("Enter");
    await expect(command).toBeVisible();
    const text = await command.innerText();
    assert(!text.includes("Approved by agent"));
    assert(!text.includes("GIT_PLATFORM_TOKEN"));
    process.stdout.write(text);
  }
  await page.evaluate(() => document.fonts.ready);
  assert(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  );
  if (screenshots) {
    const name = historical ? "advice-history" : "advice-command-phone";
    const focus = historical ? answer : command;
    await focus.evaluate((node) => node.setAttribute("data-frame", ""));
    await page.screenshot({
      path: join(screenshots, name + ".png"),
      fullPage: true,
    });
    await page.screenshot({
      path: join(screenshots, name + "-framed.png"),
      fullPage: true,
      style:
        "[data-frame] { outline: 2px solid #ce5500; outline-offset: 2px; }",
    });
  }
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
