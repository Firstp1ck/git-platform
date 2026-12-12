import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";

const { chromium, expect } = createRequire(
  new URL("../frontend/package.json", import.meta.url),
)("@playwright/test");
const { url, rid, number, passwords, screenshots } = JSON.parse(
  readFileSync(0, "utf8"),
);
const browser = await chromium.launch({ headless: true });
try {
  const errors = [];
  const pull = url + "/repos/" + rid + "/pulls/" + number;
  const button = (page, name) =>
    page.getByRole("button", { name, exact: true });
  async function open(actor, width) {
    const page = await browser.newPage({ viewport: { width, height: 900 } });
    page.on("pageerror", (error) => errors.push(error.name));
    page.setDefaultTimeout(7000);
    await page.goto(pull + "?tab=merge");
    await page.getByLabel("Username").fill(actor);
    await page.getByLabel("Password").fill(passwords[actor]);
    await page.keyboard.press("Enter");
    await expect(button(page, "Refresh review")).toBeVisible();
    return page;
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

  const reviewer = await open("bob", 320);
  await reviewer
    .getByRole("combobox", { name: "Decision", exact: true })
    .selectOption("approve");
  await reviewer
    .getByLabel("Review message")
    .fill("Checked the latest revision.");
  await capture(reviewer, "decision-phone");
  await button(reviewer, "Submit decision").press("Enter");
  await expect(
    reviewer.getByText("Decision recorded.", { exact: true }),
  ).toBeVisible();

  const author = await open("alice", 1280);
  await expect(button(author, "Submit decision")).toHaveCount(0);
  await expect(
    author.getByText("Approved", { exact: true }).first(),
  ).toBeVisible();
  await author
    .getByRole("combobox", { name: "Method", exact: true })
    .selectOption("merge");
  const sent = [];
  const receipts = [];
  await author.route("**/pulls/" + number + "/merge", async (route) => {
    sent.push(route.request().postDataJSON());
    const saved = await route.fetch();
    assert.equal(saved.status(), 200);
    receipts.push(await saved.json());
    if (sent.length === 1) await route.abort();
    else await route.fulfill({ response: saved });
  });
  await button(author, "Merge now").click();
  await expect(button(author, "Confirm merge now")).toBeEnabled();
  const question = author.getByRole("heading", { name: "Merge now?" });
  await expect(question).toBeInViewport({ ratio: 1 });
  assert(
    await question.evaluate((heading) => {
      const { x, y, width } = heading.getBoundingClientRect();
      return heading.contains(document.elementFromPoint(x + width / 2, y + 1));
    }),
    "Sticky tabs cover the confirmation heading",
  );
  await capture(author, "confirmation");
  await button(author, "Confirm merge now").click();
  await button(author, "Retry merge now").click();
  await expect(
    author.getByText("Merge verified", { exact: true }).first(),
  ).toBeVisible();
  assert.equal(sent.length, 2);
  assert(sent[0].request_id);
  assert.deepEqual(sent[0], sent[1]);
  assert.deepEqual(receipts[0], receipts[1]);
  assert(Number.isInteger(receipts[0].id));
  await author.reload();
  await expect(
    author.getByText("Merge verified", { exact: true }).first(),
  ).toBeVisible();
  await capture(author, "verified");
  await reviewer.reload();
  await expect(
    reviewer.getByText("Merge verified", { exact: true }).first(),
  ).toBeVisible();
  await capture(reviewer, "verified-phone");
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
