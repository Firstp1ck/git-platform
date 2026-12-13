import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";
import { changeMode } from "./browser_modes.mjs";

const { chromium, expect } = createRequire(
  new URL("../frontend/package.json", import.meta.url),
)("@playwright/test");
const { url, passwords, space, screenshots } = JSON.parse(
  readFileSync(0, "utf8"),
);
const browser = await chromium.launch({ headless: true });
const errors = [];
const root = url + "/repos/1/spaces";
const privateUrl = root + "/" + space;

async function signedIn(user) {
  const page = await browser.newPage({
    viewport: { width: 1280, height: 900 },
  });
  page.setDefaultTimeout(8000);
  page.on("pageerror", (error) => errors.push(error.name));
  await page.route("**/*", (route) => {
    if (new URL(route.request().url()).origin === url) return route.continue();
    errors.push("Unexpected external request");
    return route.abort();
  });
  await page.goto(url + "/login");
  await page.getByLabel("Username").fill(user);
  await page.getByLabel("Password").fill(passwords[user]);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(url + "/");
  return page;
}

async function capture(page, name, focus) {
  await page.evaluate(() => document.fonts.ready);
  await focus.scrollIntoViewIfNeeded();
  assert(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  );
  if (!screenshots) return;
  await page.screenshot({ path: join(screenshots, name + ".png") });
  await focus.evaluate((node) => node.setAttribute("data-frame", ""));
  await page.screenshot({
    path: join(screenshots, name + "-framed.png"),
    style: "[data-frame] { outline: 2px solid #ce5500; outline-offset: 2px; }",
  });
  await focus.evaluate((node) => node.removeAttribute("data-frame"));
}

async function legacy(owner) {
  await owner.goto(url + "/new");
  await expect(owner.getByRole("radio", { name: "Private" })).toBeChecked();
  await owner.getByLabel("Repository name").fill("planned-web");
  const hybrid = owner.getByRole("radio", { name: "Hybrid" });
  await hybrid.check();
  await owner.getByRole("button", { name: "Create repository" }).click();
  await expect(owner.getByRole("alert")).toContainText("does not support");
  await expect(hybrid).toBeChecked();
  await owner.goto(url + "/repos/1");
  await expect(
    owner.getByRole("link", { name: "Issues", exact: true }),
  ).toBeVisible();
  await expect(
    owner.getByRole("link", { name: "Spaces", exact: true }),
  ).toHaveCount(0);
  await owner.goto(url + "/repos/1/settings");
  await expect(
    owner.getByRole("button", { name: "Make private" }),
  ).toBeDisabled();
}

async function modes(owner) {
  const name = "web-hybrid";
  await owner.goto(url + "/new");
  await owner.getByLabel("Repository name").fill(name);
  await owner.getByRole("radio", { name: "Hybrid" }).check();
  await capture(
    owner,
    "space-creation",
    owner.getByRole("group", { name: "Repository mode" }),
  );
  await owner.getByRole("button", { name: "Create repository" }).click();
  await expect(owner).toHaveURL(/\/repos\/\d+$/);
  await expect(
    owner.getByRole("link", { name: "Spaces", exact: true }),
  ).toBeVisible();
  await owner.goto(owner.url() + "/settings?tab=access");
  for (const [from, to] of [
    ["Hybrid", "Private"],
    ["Private", "Hybrid"],
    ["Hybrid", "Public"],
    ["Public", "Hybrid"],
  ]) {
    await changeMode(owner, "alice/" + name, from, to);
  }
}

async function current(owner) {
  await modes(owner);
  await owner.goto(root);
  await owner
    .getByRole("link", { name: /Release/ })
    .first()
    .click();
  const file = owner.getByText("notes.txt", { exact: true }).first();
  await expect(file).toBeVisible();
  await capture(owner, "space-upload", file);
  await owner.setViewportSize({ width: 320, height: 820 });
  await capture(owner, "space-upload-phone", file);
  await owner.getByRole("button", { name: "Verify download" }).click();
  await expect(
    owner.getByRole("link", { name: "Download notes.txt" }),
  ).toHaveAttribute("href", /^blob:/);
  await owner.getByRole("button", { name: "Dismiss", exact: true }).click();
  await owner.getByLabel("Choose a file").setInputFiles({
    name: "feedback.txt",
    mimeType: "text/plain",
    buffer: Buffer.from("Browser feedback"),
  });
  const audience = owner.getByText(/Share with .*audience version/);
  await expect(audience).toContainText("alice");
  await expect(audience).toContainText("ben");
  await expect(audience).not.toContainText("dan");
  await owner.getByRole("button", { name: "Upload privately" }).click();
  await expect(owner.getByText(/Saved private file #/)).toBeVisible();
  await expect(owner.getByText("feedback.txt", { exact: true })).toBeVisible();
  await owner
    .getByRole("link", { name: "Pull requests", exact: true })
    .last()
    .click();
  await owner.getByText("Private review", { exact: true }).first().click();
  const comment = owner.getByRole("textbox", { name: "Comment", exact: true });
  await comment.fill("Checked in the private review.");
  await owner
    .getByRole("button", { name: "Post comment", exact: true })
    .click();
  const posted = owner.getByText("Checked in the private review.", {
    exact: true,
  });
  await expect(posted).toBeVisible();
  await capture(owner, "space-review-phone", posted);
  assert(!new URL(owner.url()).search.includes("Private"));
  const storage = await owner.evaluate(() =>
    JSON.stringify([localStorage, sessionStorage]),
  );
  assert(
    !/notes\.txt|feedback\.txt|Private review|Checked in the private review/.test(
      storage,
    ),
  );

  const outsider = await signedIn("dan");
  const unavailable = outsider.waitForResponse(
    (response) => response.url() === url + "/api/v1/repos/1/spaces/" + space,
  );
  await outsider.goto(privateUrl);
  assert.equal((await unavailable).status(), 404);
  await expect(
    outsider.getByText(
      /notes\.txt|feedback\.txt|Private review|Checked in the private review/,
    ),
  ).toHaveCount(0);
}

try {
  const owner = await signedIn("alice");
  if (space) await current(owner);
  else await legacy(owner);
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
