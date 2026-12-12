import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";

const { chromium, expect } = createRequire(
  new URL("../frontend/package.json", import.meta.url),
)("@playwright/test");
const { url, rid, password, screenshots } = JSON.parse(readFileSync(0, "utf8"));
const root = url + "/repos/" + rid;
const browser = await chromium.launch({ headless: true });
try {
  const errors = [];
  const page = await browser.newPage({
    viewport: { width: 1280, height: 900 },
  });
  page.setDefaultTimeout(8000);
  page.on("pageerror", (error) => errors.push(error.name));
  const button = (name) => page.getByRole("button", { name, exact: true });
  const link = (name) => page.getByRole("link", { name, exact: true });
  async function capture(name) {
    await page.evaluate(() => document.fonts.ready);
    assert(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
    );
    if (screenshots) {
      await page.screenshot({
        path: join(screenshots, name + ".png"),
        fullPage: true,
      });
      const focus =
        name === "published-release"
          ? "section.distribution:not(.file-list), a[href$='/tags'], a[href$='/releases']"
          : ".file-list";
      await page.screenshot({
        path: join(screenshots, name + "-framed.png"),
        fullPage: true,
        style: `${focus} { outline: 2px solid #ce5500; outline-offset: 2px; }`,
      });
    }
  }

  if (!password) {
    const fileReads = [];
    page.on("request", (request) => {
      if (request.url().includes("/attachments")) fileReads.push(request.url());
    });
    await page.goto(root + "/issues/1");
    await expect(
      page.getByRole("heading", { name: /Check the recording/ }),
    ).toBeVisible();
    await expect(page.getByLabel("Choose a file")).toHaveCount(0);
    await expect(page.getByText("capture.png")).toHaveCount(0);
    await page.goto(root + "/releases");
    await link("First build").click();
    await expect(page.getByText(/tag moved/i)).toBeVisible();
    await expect(page.getByText("release.txt", { exact: true })).toBeVisible();
    await expect(button("Add asset")).toHaveCount(0);
    assert.deepEqual(fileReads, []);
  } else {
    await page.goto(root + "/tags");
    await page.getByLabel("Username").fill("alice");
    await page.getByLabel("Password").fill(password);
    const signedIn = page.waitForResponse(url + "/api/v1/login");
    await page.keyboard.press("Enter");
    assert.equal((await signedIn).status(), 200);
    await expect(page).toHaveURL(root + "/tags");
    await page.getByLabel("Exact tag name").fill("build/v1");
    await button("Find tag").click();
    await expect(page).toHaveURL(root + "/tags?name=build%2Fv1");
    await expect(page.getByRole("heading", { name: "build/v1" })).toBeVisible();
    await expect(link("View release")).toBeVisible();
    await link("Browse source").click();
    await link("notes.txt").click();
    const file = page.getByRole("region", { name: "Source for notes.txt" });
    await expect(file).toContainText("published");
    await expect(file).not.toContainText("not the published file");

    await page.goto(root + "/releases/new");
    await page.getByLabel("Title", { exact: true }).fill("Browser build");
    await page.getByLabel("Tag name").fill("lightweight");
    await page.getByLabel("Release notes").fill("From the browser");
    await button("Pin source").click();
    await page.getByLabel("Confirm private publication").check();
    await button("Publish release").click();
    await expect(
      page.getByRole("heading", { name: "Browser build", exact: true }),
    ).toBeVisible();
    await expect(button("Add asset")).toBeVisible();
    await expect(
      page.getByText("From the browser", { exact: true }),
    ).toBeVisible();
    await capture("published-release");

    await page.setViewportSize({ width: 320, height: 780 });
    await page.goto(root + "/issues/1");
    const png = Buffer.from(
      "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
      "base64",
    );
    // Lose the first acknowledgement only after the server has committed.
    await page.evaluate(() => {
      const send = window.fetch.bind(window);
      window.uploads = [];
      window.fetch = async (path, options) => {
        const response = await send(path, options);
        if (
          options?.method === "POST" &&
          String(path).endsWith("/issues/1/attachments")
        ) {
          window.uploads.push({
            header: new Headers(options.headers).get("X-Upload-Metadata"),
            body: Array.from(new Uint8Array(options.body)),
            status: response.status,
            receipt: await response.clone().json(),
          });
          if (window.uploads.length === 1 && response.ok)
            throw new TypeError("Simulated connection loss");
        }
        return response;
      };
    });
    await page.getByLabel("Choose a file").setInputFiles({
      name: "capture.png",
      mimeType: "image/png",
      buffer: png,
    });
    await button("Attach file").click();
    await button("Retry original submission").click();
    await expect(
      page.getByRole("status").filter({ hasText: /File #\d+ saved\./ }),
    ).toBeVisible();
    await expect(
      page.getByRole("group", { name: /File #\d+ · capture\.png/ }),
    ).toBeVisible();
    const posts = await page.evaluate(() => window.uploads);
    assert.equal(posts.length, 2);
    assert.equal(posts[0].status, 200);
    assert.deepEqual(posts[0], posts[1]);
    assert.deepEqual(Buffer.from(posts[0].body), png);
    const metadata = JSON.parse(
      Buffer.from(posts[0].header, "base64url").toString(),
    );
    assert.equal(
      metadata.sha256,
      createHash("sha256").update(png).digest("hex"),
    );
    await button("Preview and verify").click();
    const image = page.getByRole("img", { name: "capture.png" });
    await expect(image).toHaveAttribute("src", /^blob:/);
    await expect.poll(() => image.evaluate((el) => el.naturalWidth)).toBe(1);
    const download = page.waitForEvent("download");
    await link("Download capture.png").click();
    assert.deepEqual(readFileSync(await (await download).path()), png);
    await capture("verified-attachment-phone");
  }
  assert.deepEqual(errors, []);
} catch (error) {
  const frame = error.stack
    ?.split("\n")
    .find((line) => line.includes("browser_distribution.mjs:"));
  console.error(error.message.slice(0, 650), frame);
  process.exitCode = 1;
} finally {
  await browser.close();
}
