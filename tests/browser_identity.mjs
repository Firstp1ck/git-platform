import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";

const { chromium, expect } = createRequire(
  new URL("../frontend/package.json", import.meta.url),
)("@playwright/test");
const { url, rid, number, password, visitorPassword, screenshots } = JSON.parse(
  readFileSync(0, "utf8"),
);
const browser = await chromium.launch({ headless: true });
try {
  const guest = await browser.newPage({
    viewport: { width: 375, height: 812 },
  });
  const owner = await browser.newPage({
    viewport: { width: 1280, height: 900 },
  });
  const errors = [];
  for (const page of [guest, owner]) {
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
  const button = (name) => owner.getByRole("button", { name, exact: true });
  const label = (name) => owner.getByLabel(name, { exact: true });
  const repo = url + "/repos/" + rid;
  await guest.goto(url + "/explore");
  await expect(
    guest.getByRole("link", { name: /alice \/ relay/ }),
  ).toBeVisible();
  await capture(guest, "explore-mobile");
  const discussion = repo + "/pulls/" + number + "?tab=discussion";
  await guest.goto(discussion);
  const reply = guest.getByText("Original revision reviewed.", { exact: true });
  await expect(reply).toBeVisible();
  await expect(guest.getByLabel("Comment", { exact: true })).toHaveCount(0);
  await expect(guest.getByRole("link", { name: "Settings" })).toHaveCount(0);

  await owner.goto(url + "/login");
  await label("Username").fill("alice");
  await label("Password").fill(password);
  await button("Sign in").click();
  await expect(
    owner.getByText("New repository", { exact: true }),
  ).toBeVisible();
  await owner.goto(repo + "/settings");
  const confirm = label("Confirm repository name");
  await expect(button("Make private")).toBeDisabled();
  await expect(owner.getByRole("heading", { name: "Audit log" })).toBeVisible();
  await capture(owner, "settings");
  await confirm.fill("alice/relay");
  await button("Make private").click();
  await expect(button("Make public")).toBeVisible();

  await guest.getByText("Refresh comparison", { exact: true }).click();
  await expect(guest.getByLabel("Username", { exact: true })).toBeVisible();
  assert.equal(
    new URL(guest.url()).searchParams.get("next"),
    discussion.slice(url.length),
  );
  await expect(reply).toHaveCount(0);
  await expect(
    guest.getByText("Retry rate-limited requests", { exact: true }),
  ).toHaveCount(0);

  await confirm.fill("alice/relay");
  await button("Make public").click();
  await expect(button("Make private")).toBeVisible();
  await guest.goto(discussion);
  await expect(reply).toBeVisible();

  await guest.getByRole("link", { name: "Sign in" }).click();
  await guest.getByLabel("Username").fill("bob");
  await guest.getByLabel("Password").fill(visitorPassword);
  await guest.getByRole("button", { name: "Sign in" }).click();
  await expect(guest).toHaveURL(discussion);
  const request = guest.getByRole("button", { name: "Request access" });
  await request.click();
  await expect(guest.getByText(/Reader access requested/)).toBeVisible();
  await button("Refresh settings").click();
  await button("Approve bob").click();
  await expect(button("Remove direct access for bob")).toBeVisible();
  const refresh = guest.getByRole("button", { name: "Refresh access" });
  await refresh.click();
  const comment = guest.getByLabel("Comment", { exact: true });
  await comment.fill("Draft while I was a member");
  await button("Remove direct access for bob").click();
  await button("Confirm removal").click();
  await expect(owner.getByText("No direct grants on this page.")).toBeVisible();
  await refresh.click();
  await expect(request).toBeVisible();
  await expect(comment).toHaveCount(0);
  await expect(reply).toBeVisible();

  await owner.goto(url + "/account");
  await label("Repository").selectOption(rid);
  await expect(label("Scope")).toHaveValue("read");
  await expect(owner.getByText(/#\d+ · account/)).toBeVisible();
  await capture(owner, "account");
  await owner.route(
    "**/api/v1/account/tokens",
    async (route) => {
      assert.equal(route.request().method(), "POST");
      const saved = await route.fetch();
      assert(saved.ok());
      await route.abort();
    },
    { times: 1 },
  );
  await label("Current password").fill(password);
  await button("Create token").click();
  await expect(owner.getByText("Token creation is unconfirmed.")).toBeVisible();
  await button("Newest").click();
  const match = owner
    .getByRole("article")
    .filter({ hasText: "Matching issuance" });
  await expect(match).toHaveCount(1);
  await match.getByRole("button", { name: /Revoke token/ }).click();
  await match.getByLabel("Current password").fill(password);
  await button("Confirm revocation").click();
  await expect(match).toHaveCount(0);
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
