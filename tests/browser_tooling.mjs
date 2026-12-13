import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";

const { chromium, expect } = createRequire(
  new URL("../frontend/package.json", import.meta.url),
)("@playwright/test");
const { url, blob, file, newPull, password, phase, screenshots, rid, number } =
  JSON.parse(readFileSync(0, "utf8"));
const browser = await chromium.launch({ headless: true });
try {
  const page = await browser.newPage({
    viewport: { width: phase === "moved" ? 1280 : 320, height: 900 },
  });
  page.setDefaultTimeout(8000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.name));
  await page.route("**/*", (route) => {
    if (new URL(route.request().url()).origin === url) return route.continue();
    errors.push("Unexpected browser request");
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

  const link = phase === "missing" ? newPull : phase === "moved" ? file : blob;
  await page.goto(link);
  await expect(page.getByLabel("Username")).toBeVisible();
  assert.equal(
    new URL(page.url()).searchParams.get("next"),
    link.slice(url.length),
  );
  await page.getByLabel("Username").fill("alice");
  await page.getByLabel("Password").fill(password);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(link);
  if (phase === "missing") {
    const alert = page.getByRole("alert").filter({ hasText: "fix/http" });
    await expect(alert).toContainText(/no longer exists/i);
    await expect(page.getByLabel("From", { exact: true })).toHaveValue(
      "fix/http",
    );
    await expect(
      page.getByRole("button", { name: "Create pull request" }),
    ).toBeDisabled();
    await capture("tooling-missing-phone", alert);
  } else if (phase === "moved") {
    const warning = page.getByText(/branch moved/i).first();
    await expect(warning).toBeVisible();
    await capture("tooling-moved", warning);
    await page.goto(blob);
    await expect(warning).toBeVisible();
    await expect(page.locator("mark")).toHaveCount(0);
    const directory = new URL(file);
    directory.searchParams.set("view", "tree");
    directory.searchParams.set("path", "old");
    await page.goto(directory.href);
    const missing = page.getByRole("alert");
    await expect(missing).toContainText(
      "The branch moved and this path is missing.",
    );
    await capture("tooling-directory", missing);
  } else {
    const target = page.locator("mark#L2");
    await expect(target).toHaveText("second");
    await capture("tooling-line-phone", target);
    const prefix =
      "env -u GIT_PLATFORM_HTTPS_ORIGIN GIT_PLATFORM_URL='" +
      url +
      "' python3.13 cli/gp.py ";
    await page.getByText("Clone with gp", { exact: true }).click();
    await expect(page.locator(".checkout .copy code")).toHaveText(
      prefix + "repo clone '" + rid + "' './repo-" + rid + "'",
    );
    await page.goto(url + "/repos/" + rid + "/pulls/" + number);
    await page.getByText("Check out with gp", { exact: true }).click();
    const checkout = page.locator(".checkout .copy code");
    await expect(checkout).toHaveText(
      prefix +
        "pr checkout '" +
        rid +
        "' '" +
        number +
        "' './repo-" +
        rid +
        "-pr-" +
        number +
        "'",
    );
    await capture("tooling-checkout-phone", page.locator(".checkout"));
    await page.goto(newPull);
    await expect(page.getByLabel("From", { exact: true })).toHaveValue(
      "fix/http",
    );
    await expect(page.getByLabel("Into", { exact: true })).toHaveValue("main");
  }
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
