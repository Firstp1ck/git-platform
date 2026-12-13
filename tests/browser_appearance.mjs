import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";

const { chromium, expect } = createRequire(
  new URL("../frontend/package.json", import.meta.url),
)("@playwright/test");
const { url, password } = JSON.parse(readFileSync(0, "utf8"));
const browser = await chromium.launch({ headless: true });
try {
  const errors = [];
  async function device() {
    const page = await browser.newPage({ colorScheme: "dark" });
    page.setDefaultTimeout(8000);
    page.on("pageerror", (error) => errors.push(error.name));
    await page.route("**/*", (route) => {
      if (new URL(route.request().url()).origin === url)
        return route.continue();
      errors.push("Unexpected external request");
      return route.abort();
    });
    await page.goto(url + "/account/appearance");
    await expect(page.locator("html")).toHaveCSS(
      "background-color",
      "rgb(16, 30, 40)",
    );
    await page.getByLabel("Username").fill("lab");
    await page.getByLabel("Password").fill(password);
    await page.getByRole("button", { name: "Sign in" }).click();
    await expect(page).toHaveURL(url + "/account/appearance");
    return page;
  }

  const first = await device();
  const root = first.locator("html");
  await expect(root).toHaveCSS("background-color", "rgb(22, 28, 38)");
  const lightMode = (page) =>
    page
      .getByRole("radiogroup", { name: "Theme", exact: true })
      .getByRole("radio", { name: "Light", exact: true });
  await lightMode(first).check();
  const lightSlot = first.getByRole("combobox", {
    name: "Light theme",
    exact: true,
  });
  await expect(lightSlot).toHaveValue("builtin:paper");
  await lightSlot.selectOption({ label: "Fjord" });
  await expect(root).not.toHaveCSS("background-color", "rgb(236, 239, 244)");
  await first.getByRole("button", { name: "Save appearance" }).click();
  await expect(root).toHaveCSS("background-color", "rgb(236, 239, 244)");
  const second = await device();
  await expect(second.locator("html")).toHaveCSS(
    "background-color",
    "rgb(22, 28, 38)",
  );
  await lightMode(second).check();
  await expect(second.locator("html")).toHaveCSS(
    "background-color",
    "rgb(236, 239, 244)",
  );
  await second
    .getByRole("radiogroup", { name: "Theme", exact: true })
    .getByRole("radio", { name: "System" })
    .check();
  await second.getByRole("button", { name: "Sign out" }).click();
  await expect(second.getByLabel("Username")).toBeVisible();
  await expect(second.locator("html")).toHaveCSS(
    "background-color",
    "rgb(16, 30, 40)",
  );
  assert.equal(
    await second.evaluate(() => JSON.stringify(localStorage).includes("Fjord")),
    false,
  );
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
