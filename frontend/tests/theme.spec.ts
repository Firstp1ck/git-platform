import { expect, test, type Page } from "@playwright/test";
import fixtures from "../../wiki/fixtures/responses.json" with { type: "json" };
import { capture, fits, open, pull, repo } from "./fixtures";

function choice(page: Page, name: string) {
  return page.getByRole("radiogroup", { name: "Theme" }).getByRole("radio", { name });
}

test("System follows the browser and explicit themes survive reload and sync between tabs", async ({
  page,
  context,
}) => {
  await page.emulateMedia({ colorScheme: "light" });
  await open(page, pull);
  const root = page.locator("html");
  await expect(choice(page, "System")).toBeChecked();
  const light = await root.evaluate((el) => getComputedStyle(el).backgroundColor);
  await page.emulateMedia({ colorScheme: "dark" });
  await expect(root).not.toHaveCSS("background-color", light);
  const dark = await root.evaluate((el) => getComputedStyle(el).backgroundColor);
  const added = page.locator(".block.added").first();
  await expect(added).toBeVisible();
  const addition = await added.evaluate((el) => getComputedStyle(el).backgroundColor);
  await expect(page.locator(".block.removed").first()).not.toHaveCSS("background-color", addition);
  await capture(page, "theme-review");

  await choice(page, "System").press("ArrowRight");
  await expect(choice(page, "Light")).toBeChecked();
  await expect(root).toHaveCSS("background-color", light);
  await page.reload();
  await expect(choice(page, "Light")).toBeChecked();
  await expect(root).toHaveCSS("background-color", light);
  await expect(added).not.toHaveCSS("background-color", addition);
  await capture(page, "theme-light");

  const other = await context.newPage();
  await other.emulateMedia({ colorScheme: "light" });
  await open(other, repo);
  await expect(choice(other, "Light")).toBeChecked();
  await choice(other, "Dark").check();
  await expect(choice(page, "Dark")).toBeChecked();
  await page.emulateMedia({ colorScheme: "light" });
  await expect(root).toHaveCSS("background-color", dark);
  await choice(page, "System").check();
  await expect(choice(other, "System")).toBeChecked();
  await expect(root).toHaveCSS("background-color", light);
  await other.close();
});

test("the mobile menu changes the theme without losing a draft", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 710 });
  await open(page, "/new");
  const name = page.getByLabel("Repository name");
  await name.fill("relay");
  const menu = page.getByRole("button", { name: "Menu" });
  await menu.click();
  await choice(page, "Dark").check();
  await expect(page.locator("html")).toHaveCSS("color-scheme", "dark");
  await capture(page, "theme-menu");
  await page.keyboard.press("Escape");
  await expect(menu).toBeFocused();
  await expect(name).toHaveValue("relay");
  await fits(page);
});

test("guests can change the theme with storage disabled", async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(window, "localStorage", {
      get() {
        throw new DOMException("Blocked", "SecurityError");
      },
    });
  });
  await page.setViewportSize({ width: 320, height: 710 });
  await open(page, "/login", {
    "/session": (route) => route.fulfill({ json: fixtures.logout }),
    "/explore": (route) => route.fulfill({ json: { items: [], next: null } }),
  });
  await choice(page, "Dark").check();
  await expect(page.locator("html")).toHaveCSS("color-scheme", "dark");
  await capture(page, "theme-login");
  await page.getByRole("link", { name: "Explore" }).click();
  await expect(page.getByRole("banner")).toBeVisible();
  await expect(choice(page, "Dark")).toBeChecked();
  await capture(page, "theme-guest");
  await choice(page, "Light").check();
  await expect(page.locator("html")).toHaveCSS("color-scheme", "light");
});
