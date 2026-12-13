import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";

const { chromium, expect } = createRequire(
  new URL("../frontend/package.json", import.meta.url),
)("@playwright/test");
const { url, rid, python, script, token, home } = JSON.parse(
  readFileSync(0, "utf8"),
);
const browser = await chromium.launch({ headless: true });
try {
  const page = await browser.newPage({ viewport: { width: 375, height: 800 } });
  page.setDefaultTimeout(8000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.name));
  await page.route("**/*", (route) => {
    if (new URL(route.request().url()).origin === url) return route.continue();
    errors.push("Unexpected external request");
    return route.abort();
  });
  const profile = url + "/api/v1/people/bob";
  const bio = page.getByText("I collect guides.", { exact: true });
  const pin = page.locator('a[href="/repos/' + rid + '"]');
  await page.goto(url + "/people/bob");
  await expect(bio).toBeVisible();
  await expect(pin.first()).toBeVisible();

  // The first response is authorized. Withdraw the star before the pins request reaches the host.
  const visible = page.waitForResponse(
    (response) => response.url() === profile && response.status() === 200,
  );
  await page.route(
    profile + "/pins",
    async (route) => {
      await visible;
      execFileSync(python, ["-B", script, "--json", "repo", "unstar", rid], {
        cwd: home,
        env: {
          HOME: home,
          PATH: process.env.PATH,
          GIT_PLATFORM_URL: url,
          GIT_PLATFORM_TOKEN: token,
        },
        stdio: "pipe",
        timeout: 8000,
      });
      await route.continue();
    },
    { times: 1 },
  );
  await Promise.all([
    page.waitForResponse(
      (response) =>
        response.url() === profile + "/pins" && response.status() === 404,
    ),
    page.waitForResponse(
      (response) => response.url() === profile && response.status() === 404,
    ),
    page.reload(),
  ]);
  await expect(page.getByRole("alert").first()).toBeVisible();
  await expect(bio).toHaveCount(0);
  await expect(pin).toHaveCount(0);
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
