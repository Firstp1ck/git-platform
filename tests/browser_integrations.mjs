import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";

const { chromium, expect } = createRequire(
  new URL("../frontend/package.json", import.meta.url),
)("@playwright/test");
const { url, rid, cookies, delivery, screenshots } = JSON.parse(
  readFileSync(0, "utf8"),
);
const root = url + "/repos/" + rid;
const browser = await chromium.launch({ headless: true });
const errors = [];
const button = (page, name) => page.getByRole("button", { name, exact: true });
const link = (page, name) => page.getByRole("link", { name, exact: true });

async function asUser(user) {
  const page = await browser.newPage({
    viewport: { width: 1280, height: 900 },
  });
  page.setDefaultTimeout(8000);
  page.on("pageerror", (error) => errors.push(error.name));
  await page.context().addCookies(cookies[user]);
  return page;
}

async function capture(page, name, selector) {
  await page.evaluate(() => document.fonts.ready);
  assert(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
    name,
  );
  if (!screenshots) return;
  await expect(page.locator(selector)).toHaveCount(1);
  await page.screenshot({
    path: join(screenshots, name + ".png"),
    fullPage: true,
  });
  await page.screenshot({
    path: join(screenshots, name + "-framed.png"),
    fullPage: true,
    style: selector + " { outline: 2px solid #ce5500; outline-offset: 2px; }",
  });
}

try {
  const writer = await asUser("bob");
  await writer.goto(root + "/issues/new");
  await writer.getByLabel("Title").fill("Review formatter output");
  await writer
    .getByLabel("Description")
    .fill("Keep this proposed issue on hold.");
  await writer.getByLabel("Declare an automated contribution").press("Space");
  await writer.getByLabel("Tool name").fill("formatter");
  await writer.getByLabel("Confirm private submission").check();
  await button(writer, "Submit contribution").press("Enter");
  await expect(button(writer, "Withdraw contribution")).toBeVisible();
  await expect(button(writer, "Publish issue")).toHaveCount(0);
  const proposal = writer.url();
  assert(proposal.startsWith(root + "/contributions/"));

  const owner = await asUser("alice");
  await owner.goto(proposal);
  await button(owner, "Publish issue").press("Enter");
  await expect(button(owner, "Cancel")).toBeFocused();
  await capture(owner, "moderation", "section.integrations article.panel");
  await button(owner, "Confirm publication").press("Enter");
  await link(owner, "View issue #3").click();
  await expect(owner.locator(".attribution")).toContainText(
    "Automated by formatter",
  );
  await writer.reload();
  await expect(link(writer, "View issue #3")).toBeVisible();
  await expect(button(writer, "Withdraw contribution")).toHaveCount(0);

  await owner.goto(root + "/settings?tab=integrations");
  await owner.getByLabel("Destination").selectOption("releases");
  await expect(
    owner.getByText("Release notifier", { exact: true }),
  ).toBeVisible();
  await expect(owner.getByLabel("issue.opened")).toHaveCount(0);
  await owner.getByLabel("release.published").press("Space");
  await owner.getByLabel("Confirm private event sharing").press("Space");
  const panel = ".integrations .configuration > section:first-child";
  await capture(owner, "extensions-desktop", panel);
  await owner.setViewportSize({ width: 320, height: 800 });
  await capture(owner, "extensions-phone", panel);
  await button(owner, "Subscribe").press("Enter");
  await expect(button(owner, "Remove releases")).toBeVisible();
  await owner.reload();
  await expect(
    owner.getByText("Release notifier", { exact: true }),
  ).toBeVisible();
  await button(owner, "Remove releases").press("Enter");
  await button(owner, "Confirm removal").press("Enter");
  await expect(
    owner.getByRole("heading", { name: "Event subscriptions" }),
  ).toBeFocused();
  await expect(button(owner, "Remove releases")).toHaveCount(0);
  await owner.getByLabel("Delivery status").selectOption("stopped");
  await button(owner, "Filter deliveries").press("Enter");
  const selected = link(owner, "Delivery #" + delivery + " · issue.opened");
  await expect(selected).toBeVisible();
  await expect(selected).toHaveAttribute("href", /status=stopped/);
  await expect(owner).toHaveURL(/status=stopped/);
  const filtered = owner.url();
  await selected.press("Enter");
  await expect(
    owner.getByRole("heading", { name: "Delivery #" + delivery, exact: true }),
  ).toBeFocused();
  await expect(owner.getByText("Attempts 0/4")).toBeVisible();
  await expect(button(owner, "Retry delivery now")).toHaveCount(0);
  await expect(link(owner, "Back to deliveries")).toHaveAttribute(
    "href",
    /status=stopped/,
  );
  await capture(
    owner,
    "delivery-phone",
    ".integrations .security > section.panel",
  );
  await owner.goBack();
  await expect(owner).toHaveURL(filtered);
  await expect(
    owner.getByRole("heading", { name: "Delivery history" }),
  ).toBeFocused();
  await expect(owner.getByLabel("Delivery status")).toHaveValue("stopped");
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
