import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";

const { chromium, expect } = createRequire(
  new URL("../frontend/package.json", import.meta.url),
)("@playwright/test");
const { url, password, owned, guide, older, screenshots } = JSON.parse(
  readFileSync(0, "utf8"),
);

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
    await focus.evaluate((node) => node.setAttribute("data-frame", ""));
    await page.screenshot({ path: join(screenshots, name + ".png") });
    await page.screenshot({
      path: join(screenshots, name + "-framed.png"),
      style:
        "[data-frame] { outline: 2px solid #ce5500; outline-offset: 2px; }",
    });
    await focus.evaluate((node) => node.removeAttribute("data-frame"));
  }
  function repository(id) {
    return page.locator('a[href="/repos/' + id + '"]').first();
  }

  const home = "/?q=manual&language=python";
  await page.goto(url + home);
  await expect(page.getByLabel("Username")).toBeVisible();
  assert.equal(new URL(page.url()).searchParams.get("next"), home);
  await page.getByLabel("Username").fill("bob");
  await page.getByLabel("Password").fill(password);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(url + home);
  await expect(repository(owned)).toBeVisible();
  await capture("library", repository(owned));

  await page.goto(url + "/starred?q=guide-01&ownership=others");
  await expect(repository(older)).toBeVisible();
  await expect(page.getByRole("link", { name: /guide-02/ })).toHaveCount(0);
  await capture("stars", repository(older));
  await page.goto(url + "/feed");
  await expect(repository(guide)).toBeVisible();
  await expect(page.getByText(/python/i).first()).toBeVisible();
  await expect(page.getByText(/typescript/i).first()).toBeVisible();
  await capture("feed", repository(guide));
  await repository(guide).click();
  const heading = page.getByRole("heading", { name: "Guide", exact: true });
  const file = page.getByRole("link", { name: "index.PY", exact: true });
  await expect(heading).toBeVisible();
  await expect(file).toBeVisible();
  assert((await heading.boundingBox()).y < (await file.boundingBox()).y);
  await capture("readme", heading);
  const jump = page.getByRole("link", { name: "Jump to files" });
  await jump.press("Enter");
  await expect(file).toBeInViewport();

  await page.setViewportSize({ width: 320, height: 850 });
  await page.goto(url + "/repos/" + owned);
  const toggle = page.getByRole("button", { name: "Switch repository" });
  await toggle.press("Enter");
  const search = page.getByRole("searchbox");
  await expect(search).toBeFocused();
  await expect(repository(older)).toHaveCount(0);
  await search.fill("guide-01");
  await expect(repository(older)).toBeVisible();
  await capture("switcher-phone", search);
  await search.press("Escape");
  await expect(toggle).toBeFocused();
  await expect(repository(older)).toHaveCount(0);

  await page.goto(url + "/account/pins");
  const button = (name) => page.getByRole("button", { name, exact: true });
  await button("Add bob/manual").click();
  await button("Starred").click();
  await page.getByRole("searchbox").fill("guide-01");
  await button("Add alice/guide-01").click();
  await button("Move alice/guide-01 up").press("Enter");
  await expect(button("Move alice/guide-01 up")).toBeDisabled();
  await expect(button("Save pins")).toBeDisabled();
  await page.getByLabel("I agree to make these public").check();
  await page.locator(".pin-order").evaluate((node) => node.scrollIntoView());
  await capture("pins-phone", page.locator(".pin-order"));
  await button("Save pins").click();
  await expect(page.getByText(/Save confirmed. Showing/)).toBeVisible();
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
