import { execFileSync } from "node:child_process";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";

const { chromium, expect } = createRequire(
  new URL("../frontend/package.json", import.meta.url),
)("@playwright/test");
const { url, rid, project, push, password, oid, screenshots } = JSON.parse(
  readFileSync(0, "utf8"),
);
const browser = await chromium.launch({ headless: true });
try {
  const mobile = await browser.newPage({
    viewport: { width: 320, height: 800 },
  });
  const writer = await browser.newPage({
    viewport: { width: 1280, height: 900 },
  });
  const errors = [];
  for (const page of [mobile, writer]) {
    page.setDefaultTimeout(7000);
    page.on("pageerror", (error) => errors.push(error.name));
  }
  async function capture(page, name) {
    await page.evaluate(() => document.fonts.ready);
    assert(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
    );
    if (screenshots)
      await page.screenshot({
        path: join(screenshots, name + ".png"),
        fullPage: true,
      });
  }

  const repo = url + "/repos/" + rid;
  await mobile.goto(url + "/r/alice/relay");
  await expect(mobile).toHaveURL(repo);
  await expect(
    mobile.getByText("relay-core", { exact: true }).first(),
  ).toBeVisible();
  await mobile.goto(url + "/people/alice");
  await expect(mobile.getByText("Maintainer of Relay.")).toBeVisible();
  await expect(
    mobile.locator('a[href="/repos/' + rid + '"]').first(),
  ).toBeVisible();
  await capture(mobile, "profile-phone");

  await mobile.goto(url + "/search/code?q=retry&mode=symbol&definitions=1");
  const hit = mobile
    .locator('a[href^="/repos/' + rid + '?"][href*="origin=code"]')
    .first();
  const original = mobile
    .locator("summary,button[aria-expanded]")
    .filter({ hasText: "relay-core" })
    .first();
  await expect(original).toBeVisible();
  if (!(await hit.isVisible())) await original.click();
  await expect(hit).toBeVisible();
  await expect(original).toContainText(/1 likely definition of 1 match$/);
  await capture(mobile, "code-search-phone");
  await hit.click();
  await expect(mobile.locator("mark#L1")).toContainText("def retry(response):");
  const current = new URL(mobile.url());
  assert.equal(current.searchParams.get("oid"), oid);
  assert.equal(current.searchParams.get("path"), "src/retry.py");
  execFileSync(
    "git",
    ["-C", push.source, "push", push.remote, "HEAD:refs/heads/main"],
    {
      timeout: 15000,
      stdio: "pipe",
      env: {
        PATH: process.env.PATH,
        GIT_CONFIG_GLOBAL: "/dev/null",
        GIT_CONFIG_NOSYSTEM: "1",
        GIT_TERMINAL_PROMPT: "0",
        GIT_ASKPASS: push.ask,
        TEST_ACTOR: "alice",
        GIT_PLATFORM_TOKEN: push.token,
      },
    },
  );
  await mobile.locator('a[href^="/search/code?"]').first().click();
  await expect(mobile.getByText(/The branch moved/)).toBeVisible();
  await expect(hit).not.toHaveAttribute("href", new RegExp(oid));
  await expect(mobile).toHaveURL(/\/search\/code\?/);
  const query = new URL(mobile.url()).searchParams;
  assert.equal(query.get("mode"), "symbol");
  assert.equal(query.get("definitions"), "1");
  assert.equal(query.get("q"), "retry");

  await writer.goto(url + "/login");
  await writer.getByLabel("Username").fill("casey");
  await writer.getByLabel("Password").fill(password);
  await writer.keyboard.press("Enter");
  await expect(writer).toHaveURL(url + "/");
  const board = repo + "/projects/" + project;
  await writer.goto(board);
  await expect(
    writer.getByText("Release readiness", { exact: true }).first(),
  ).toBeVisible();
  const card = writer.getByRole("combobox", {
    name: /column.*pull|pull.*column/i,
  });
  await expect(card).toHaveValue("planned");
  await card.selectOption("active");
  await writer
    .getByRole("button", { name: /^Apply change to Pull request #/i })
    .click();
  await expect(
    writer.locator("section[aria-labelledby=active] article[id^=pull-]"),
  ).toBeFocused();
  await expect(card).toHaveValue("active");
  await writer.reload();
  await expect(card).toHaveValue("active");
  await capture(writer, "project");
  await mobile.goto(board);
  await expect(
    mobile.getByText(/Retry rate-limited requests/).first(),
  ).toBeVisible();
  await expect(mobile.getByRole("combobox")).toHaveCount(0);
  await capture(mobile, "project-phone");
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
