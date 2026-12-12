import { execFileSync } from "node:child_process";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";

const { chromium, expect } = createRequire(
  new URL("../frontend/package.json", import.meta.url),
)("@playwright/test");
const { url, rid, number, issue, thread, password, screenshots, revokeIn } =
  JSON.parse(readFileSync(0, "utf8"));
const browser = await chromium.launch({ headless: true });
try {
  const page = await browser.newPage({
    viewport: { width: 1280, height: 800 },
  });
  page.setDefaultTimeout(6000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  const text = (value) => page.getByText(value, { exact: true });
  const label = (value) => page.getByLabel(value, { exact: true });
  const link = (name) => page.getByRole("link", { name, exact: true });
  const repo = url + "/repos/" + rid;
  async function capture(name) {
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
  if (revokeIn) {
    await page.goto(repo + "/pulls/" + number + "?tab=discussion");
    await label("Username").fill("bob");
    await label("Password").fill(password);
    await page.keyboard.press("Enter");
    await expect(text("Reviewed in the CLI.")).toBeVisible();
    await label("Comment").fill("Draft on a private review");
    execFileSync(
      "backend/.venv/bin/python",
      ["backend/manage.py", "revoke", "alice/relay", "bob"],
      {
        env: { PATH: process.env.PATH, GIT_PLATFORM_DATA: revokeIn },
        timeout: 10000,
      },
    );
    await text("Refresh comparison").click();
    await expect(text("Repository unavailable")).toBeVisible();
    await expect(label("Comment")).toHaveCount(0);
    await expect(text("Reviewed in the CLI.")).toHaveCount(0);
  } else {
    await page.goto(url);
    await label("Username").fill("alice");
    await page.keyboard.press("Tab");
    await expect(label("Password")).toBeFocused();
    await page.keyboard.type(password);
    await page.keyboard.press("Enter");
    await text("New repository").click();
    await label("Repository name").fill("web-sample");
    await text("Create repository").click();
    await expect(text("This repository is empty")).toBeVisible();
    await page.goto(repo);
    await link("src").click();
    await link("retry.py").click();
    await expect(page.getByRole("region")).toContainText(
      "return response.status >= 500",
    );
    await label("Branch").selectOption("fix/http");
    await expect(page.getByRole("region")).toContainText("429");
    await page.goBack();
    await expect(page.getByRole("region")).toContainText(
      "return response.status >= 500",
    );
    await page.goForward();
    await expect(page.getByRole("region")).toContainText("429");
    await link("Pull requests").click();
    await page
      .getByRole("link", { name: /Retry rate-limited requests/ })
      .click();
    await expect(page).toHaveURL(repo + "/pulls/" + number);
    await link("src/retry.py").click();
    const patch = page.getByRole("region");
    await expect(patch).toContainText("429");
    await page.reload();
    await expect(patch).toContainText("429");
    await page.evaluate(() => document.fonts.ready);
    if (screenshots)
      await page.screenshot({ path: join(screenshots, "desktop.png") });
    await page.emulateMedia({ reducedMotion: "reduce" });
    for (const width of [640, 375, 320]) {
      await page.setViewportSize({ width, height: 812 });
      await expect(patch).toBeVisible();
      assert(
        await page.evaluate(
          () => document.documentElement.scrollWidth <= innerWidth,
        ),
      );
      if (screenshots && width === 375)
        await page.screenshot({
          path: join(screenshots, "mobile.png"),
          fullPage: true,
        });
    }
    await page.getByRole("link", { name: /Discussion/ }).click();
    await expect(text("Please cover the retry limit.")).toBeVisible();
    const draft = "I will add a test for the retry limit.";
    await label("Comment").fill(draft);
    // Drop the acknowledgement only after Django has committed the write.
    await page.route(
      "**/comments",
      async (route) => {
        const saved = await route.fetch();
        assert(saved.ok());
        await route.abort();
      },
      { times: 1 },
    );
    await text("Post comment").click();
    await expect(text("Retry comment")).toBeVisible();
    await expect(label("Comment")).toHaveValue(draft);
    await text("Retry comment").click();
    await expect(text("Comment posted.")).toBeVisible();
    await page.reload();
    await expect(text(draft)).toHaveCount(1);
    await page.setViewportSize({ width: 1280, height: 800 });
    await page.goto(
      repo + "/pulls/" + number + "?tab=discussion&thread=" + thread,
    );
    await expect(text("Should 429 retry?")).toBeVisible();
    await expect(text("Yes, after a delay.")).toBeVisible();
    await page
      .getByRole("article")
      .filter({ hasText: "Should 429 retry?" })
      .getByRole("button", { name: "Reply", exact: true })
      .click();
    await label("Reply to thread #" + thread).fill("I will test the delay.");
    await text("Post reply").click();
    await expect(text("Reply posted.")).toBeVisible();
    await page.reload();
    await expect(text("I will test the delay.")).toBeVisible();
    await capture("thread");
    await page.goto(repo + "/search?ref=fix%2Fhttp&q=429");
    const match = page.getByRole("link", { name: /src\/retry\.py/ });
    await expect(match).toBeVisible();
    await capture("search");
    await match.click();
    await expect(page).toHaveURL(/[?&]line=2(&|$)/);
    await expect(page.getByRole("region")).toContainText("429");
    await page.goBack();
    await expect(match).toBeVisible();
    await page.goto(url + "/notifications");
    const issueNotice = page.getByRole("link", {
      name: /Check retry behavior/,
    });
    await expect(issueNotice).toBeVisible();
    await capture("inbox");
    await page
      .locator(".notification")
      .filter({ has: issueNotice })
      .getByRole("button", { name: /Done/i })
      .click();
    await expect(issueNotice).toHaveCount(0);
    await page.goto(repo + "/issues/" + issue);
    await expect(text("Linked the fix.")).toBeVisible();
    await expect(
      page.getByRole("link", { name: /Cover status 429/ }).first(),
    ).toBeVisible();
    await label("Comment").fill("Verified against the current patch.");
    await text("Post comment").click();
    await expect(text("Verified against the current patch.")).toBeVisible();
    await page.reload();
    await expect(text("Verified against the current patch.")).toBeVisible();
    await expect(
      page.getByRole("link", { name: /Cover status 429/ }).first(),
    ).toBeVisible();
    await capture("issue");
    await page.setViewportSize({ width: 375, height: 812 });
    await capture("issue-mobile");
    await page.setViewportSize({ width: 1280, height: 800 });
    await link("Pull requests").click();
    await text("New pull request").click();
    await label("From").selectOption("fix/http");
    await label("Into").selectOption("main");
    await label("Title").fill("Review the retry policy from the web");
    await text("Create pull request").click();
    await expect(
      page.getByRole("heading", {
        name: /Review the retry policy from the web/,
      }),
    ).toBeVisible();
    await text("Sign out").click();
    await expect(label("Username")).toBeVisible();
  }
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
