import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";

const { chromium, expect } = createRequire(
  new URL("../frontend/package.json", import.meta.url),
)("@playwright/test");
const { url, password } = JSON.parse(readFileSync(0, "utf8"));
const browser = await chromium.launch({ headless: true });
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(8000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.name));
  const relay = page.locator('a[href="/repos/1"]').first();
  await page.goto(url + "/");
  await page.getByLabel("Username").fill("alice");
  await page.getByLabel("Password").fill(password);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(relay).toBeVisible();

  for (const [path, query, api] of [
    ["/", "?sort=name", "/library"],
    ["/starred", "?page=2", "/library/stars"],
  ]) {
    const missing = page.waitForResponse(
      (r) =>
        new URL(r.url()).pathname === "/api/v1" + api && r.status() === 404,
    );
    await page.goto(url + path + query);
    await missing;
    const fallback = page.locator('main a[href="' + path + '"]').last();
    await expect(fallback).toBeVisible();
    await expect(relay).toHaveCount(0);
    await fallback.click();
    await expect(page).toHaveURL(url + path);
    await expect(relay).toBeVisible();
  }

  const pins = url + "/api/v1/people/alice/pins";
  const unsupported = page.waitForResponse(
    (r) => r.url() === pins && r.status() === 404,
  );
  await page.goto(url + "/people/alice");
  await unsupported;
  await expect(relay).toBeVisible();
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
