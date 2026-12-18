import { expect, test, type Page, type Route } from "@playwright/test";
import sample from "../../wiki/fixtures/appearance.json" with { type: "json" };
import fixtures from "../../wiki/fixtures/responses.json" with { type: "json" };
import { capture, failure, fits, open, pull } from "./fixtures";

const path = "/account/appearance";
const publicCatalog = (r: Route) => r.fulfill({ json: sample.catalog });
const initial = (r: Route) => r.fulfill({ json: sample.initial });
const saved = (r: Route) => r.fulfill({ json: sample.saved });
const button = (page: Page, name: string) => page.getByRole("button", { name, exact: true });
const slot = (page: Page, mode: string) => page.getByRole("combobox", { name: mode + " theme" });
const root = (page: Page) => page.locator("html");
const sampleBox = (page: Page) => page.locator(".appearance-sample");
const stock = "rgb(232, 239, 244)";
const paper = "rgb(243, 234, 216)";
const fjord = "rgb(22, 28, 38)";
const harbor = "rgb(16, 30, 40)";

async function invalidate(page: Page, channel = "appearance") {
  await page.evaluate((channel) => {
    const bus = new BroadcastChannel("git-platform-" + channel);
    bus.postMessage("changed");
    bus.close();
  }, channel);
}

async function readable(page: Page, selector: string, focus = false) {
  const ratio = await page
    .locator(selector)
    .first()
    .evaluate((element, focus) => {
      const style = getComputedStyle(element);
      let background: Element | null = focus ? element.parentElement : element;
      while (background && getComputedStyle(background).backgroundColor === "rgba(0, 0, 0, 0)")
        background = background.parentElement;
      function luminance(value: string) {
        const [r, g, b] = value.match(/\d+/g)!.map((component) => {
          const c = Number(component) / 255;
          return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
        });
        return r! * 0.2126 + g! * 0.7152 + b! * 0.0722;
      }
      const a = luminance(focus ? style.outlineColor : style.color);
      const b = luminance(getComputedStyle(background!).backgroundColor);
      return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
    }, focus);
  expect(ratio, selector).toBeGreaterThanOrEqual(focus ? 3 : 4.5);
}

test("account navigation, preview, keyboard and phone keep a private draft separate from both active modes", async ({
  page,
}) => {
  await page.emulateMedia({ colorScheme: "light", reducedMotion: "reduce" });
  await open(page, "/account", {
    "/themes": publicCatalog,
    [path]: saved,
    "/account/tokens": (r) => r.fulfill({ json: { items: [], next: null } }),
  });
  await page.getByRole("link", { name: "Appearance" }).click();
  await expect(slot(page, "Light")).toHaveValue("builtin:paper");
  await expect(root(page)).toHaveCSS("background-color", paper);
  await expect(slot(page, "Light").locator('option[value="shared:harbor"]')).toHaveCount(0);
  await slot(page, "Dark").selectOption("shared:harbor");
  await expect(sampleBox(page)).toHaveCSS("background-color", harbor);
  await button(page, "Duplicate").press("Enter");
  const name = page.getByLabel("Theme name");
  await expect(name).toBeFocused();
  await name.fill("Harbor fog");
  await page.getByLabel("Canvas", { exact: true }).fill("#1f3145");
  await expect(sampleBox(page)).toHaveCSS("background-color", "rgb(31, 49, 69)");
  await expect(root(page)).toHaveCSS("background-color", paper);
  await button(page, "Use for dark").click();
  await page.emulateMedia({ colorScheme: "dark" });
  await expect(root(page)).toHaveCSS("background-color", fjord);
  await expect(name).toHaveValue("Harbor fog");
  await page.getByRole("radio", { name: "Light" }).check();
  await expect(root(page)).toHaveCSS("background-color", paper);
  await button(page, "Show context").focus();
  await page.keyboard.press("Enter");
  await expect(sampleBox(page)).toContainText("return result");
  await button(page, "Hide context").click();
  await page.mouse.move(0, 0);
  await page.evaluate(() => window.scrollTo(0, 0));
  await capture(page, "appearance-desktop");
  await page.setViewportSize({ width: 320, height: 710 });
  await capture(page, "appearance-phone");
  await page.setViewportSize({ width: 640, height: 410 });
  await page.evaluate(() => {
    document.body.style.zoom = "2";
  });
  await fits(page);
  await page.evaluate(() => {
    document.body.style.zoom = "1";
  });
  await page.getByRole("link", { name: "Account", exact: true }).click();
  await button(page, "Stay").click();
  await expect(name).toHaveValue("Harbor fog");
  await button(page, "Cancel").click();
  await expect(slot(page, "Dark")).toHaveValue(sample.saved.settings.dark);
  expect(await page.evaluate(() => JSON.stringify(localStorage))).not.toContain("Harbor");
});
test("changing the account palette refetches both tabs without overwriting another tab's draft", async ({
  page,
  context,
}) => {
  const other = await context.newPage();
  let committed = false;
  const handler = (r: Route) => {
    if (r.request().method() === "POST") {
      const post = r.request().postDataJSON();
      expect(Object.keys(post).sort()).toEqual(["request_id", "settings", "version"]);
      expect(post.version).toBe("0");
      expect(post.request_id).toMatch(/^[0-9a-f-]{36}$/);
      expect(JSON.parse(post.settings)).toEqual({
        ...sample.initial.settings,
        light: "builtin:paper",
      });
      committed = true;
      return r.fulfill({ json: sample.ack });
    }
    return r.fulfill({
      json: committed
        ? { ...sample.saved, settings: { ...sample.initial.settings, light: "builtin:paper" } }
        : sample.initial,
    });
  };
  for (const tab of [page, other]) {
    await open(tab, path, { "/themes": publicCatalog, [path]: handler });
    await expect(slot(tab, "Light")).toHaveValue("default");
  }
  await slot(other, "Light").selectOption("builtin:forest");
  await slot(page, "Light").selectOption("builtin:paper");
  await button(page, "Save appearance").click();
  for (const tab of [page, other]) await expect(root(tab)).toHaveCSS("background-color", paper);
  await expect(slot(other, "Light")).toHaveValue("builtin:forest");
  await expect(button(other, "Save appearance")).toBeDisabled();
  await button(other, "Reload saved appearance").click();
  await expect(slot(other, "Light")).toHaveValue("builtin:paper");
  await other.close();
});
test("lost responses reuse the same request and a replay only applies the latest GET", async ({
  page,
}) => {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => (release = resolve));
  const posts: unknown[] = [];
  await open(page, path, {
    "/themes": publicCatalog,
    [path]: async (r) => {
      if (r.request().method() === "GET")
        return r.fulfill({
          json: posts.length ? { ...sample.saved, version: 3 } : sample.initial,
        });
      posts.push(r.request().postDataJSON());
      if (posts.length === 1) {
        await gate;
        return r.abort();
      }
      return r.fulfill({ json: sample.ack });
    },
  });
  await slot(page, "Light").selectOption("builtin:forest");
  await button(page, "Save appearance").click();
  await expect(button(page, "Saving…")).toBeDisabled();
  await expect(slot(page, "Dark")).toBeDisabled();
  release();
  await expect(button(page, "Retry save")).toBeEnabled();
  await expect(slot(page, "Light")).toHaveValue("builtin:forest");
  await expect(root(page)).toHaveCSS("background-color", stock);
  await button(page, "Retry save").click();
  await expect(root(page)).toHaveCSS("background-color", paper);
  await expect(slot(page, "Light")).toHaveValue("builtin:paper");
  expect(posts).toHaveLength(2);
  expect(posts[1]).toEqual(posts[0]);
});
test("a rejected save keeps edits and a stale version requires an explicit reload", async ({
  page,
}) => {
  let posts = 0;
  await open(page, path, {
    "/themes": publicCatalog,
    [path]: (r) => {
      if (r.request().method() === "GET") return posts === 2 ? saved(r) : initial(r);
      expect(r.request().postDataJSON().version).toBe("0");
      return ++posts === 1
        ? failure(r, 400, "invalid_input")
        : r.fulfill({ status: 409, json: sample.conflict });
    },
  });
  await button(page, "Create").click();
  const name = page.getByLabel("Theme name");
  await name.fill("Local work");
  await button(page, "Save appearance").click();
  await expect(page.getByRole("alert")).toContainText("invalid_input");
  await expect(name).toHaveValue("Local work");
  await button(page, "Save appearance").click();
  await expect(page.getByText(sample.conflict.detail)).toBeVisible();
  await expect(name).toHaveValue("Local work");
  await expect(button(page, "Save appearance")).toBeDisabled();
  await button(page, "Reload saved appearance").click();
  await expect(slot(page, "Light")).toHaveValue("builtin:paper");
});
test("restricted, legacy and unavailable reads do not break navigation, and retry checks the GET identity", async ({
  page,
}) => {
  let attempt = 0;
  await page.addInitScript(() =>
    Object.defineProperty(window, "BroadcastChannel", { value: undefined }),
  );
  await open(page, path, {
    [path]: (r) => {
      switch (++attempt) {
        case 1:
          return failure(r, 404, "not_found");
        case 2:
          return failure(r, 401, "auth_required");
        case 3:
          return r.fulfill({ json: { ...sample.saved, user: "alice" } });
        default:
          return saved(r);
      }
    },
  });
  await expect(page.getByText(/does not support account themes/)).toBeVisible();
  const retry = button(page, "Retry").last();
  await retry.click();
  await expect(page.getByText("Rejected auth_required")).toBeVisible();
  await retry.click();
  await expect(page.getByText("Your account changed. Reload the page.")).toBeVisible();
  await expect(root(page)).toHaveCSS("background-color", stock);
  await expect(page.getByText("Fjord")).toHaveCount(0);
  await retry.click();
  await expect(root(page)).toHaveCSS("background-color", paper);
  await expect(slot(page, "Light")).toHaveValue("builtin:paper");
});
test("a guest sees the public default, while explicit stock and unavailable shared IDs survive unrelated saves", async ({
  page,
}) => {
  let user: string | null = null;
  let reads = 0;
  await page.emulateMedia({ colorScheme: "dark" });
  await open(page, path, {
    "/themes": publicCatalog,
    "/session": (r) => r.fulfill({ json: { ...fixtures.session, user } }),
    "/login": (r) => {
      user = "lab";
      return r.fulfill({ json: fixtures.session });
    },
    [path]: (r) => {
      reads++;
      const settings = {
        ...sample.initial.settings,
        light: "shared:harbor",
        dark: "builtin:stock",
      };
      if (r.request().method() === "POST") {
        expect(JSON.parse(r.request().postDataJSON().settings)).toMatchObject({
          light: "shared:harbor",
          dark: "builtin:stock",
        });
        return r.fulfill({ json: sample.ack });
      }
      return r.fulfill({ json: { ...sample.initial, settings, version: reads > 1 ? 1 : 0 } });
    },
  });
  await expect(root(page)).toHaveCSS("background-color", harbor);
  await page.getByLabel("Username").fill("lab");
  expect(reads).toBe(0);
  await page.getByLabel("Password").fill("example-only");
  await button(page, "Sign in").click();
  await expect(page).toHaveURL(/account\/appearance$/);
  await expect(root(page)).toHaveCSS("background-color", "rgb(14, 21, 31)");
  await expect(page.getByText(/has no light palette/)).toBeVisible();
  await button(page, "Create").click();
  await button(page, "Save appearance").click();
  await expect(page.getByText(/latest saved appearance/)).toBeVisible();
  expect(reads).toBe(3);
});

test("imports reject invalid files, preview ignored roles, and export a portable round trip", async ({
  page,
}) => {
  await open(page, path, { "/themes": publicCatalog, [path]: initial });
  const upload = (content: string) =>
    page.locator("input[type=file]").setInputFiles({
      name: "palette.json",
      mimeType: "application/json",
      buffer: Buffer.from(content),
    });
  const palette = sample.saved.settings.themes[0]!.palette;
  for (const bad of [
    "{",
    " ".repeat(16385),
    JSON.stringify({ ...palette, css: "body{}" }),
    JSON.stringify({ ...palette, canvas: "#e5e9f0" }),
  ]) {
    await upload(bad);
    await expect(page.getByRole("alert")).toBeVisible();
    await expect(page.getByText("0 of 16 personal")).toBeVisible();
    await expect(button(page, "Save appearance")).toBeDisabled();
  }
  const { canvas, accent, colors, ...metadata } = palette;
  await upload(
    JSON.stringify({
      ...metadata,
      id: "fjord",
      colors: { canvas, accent, ...colors, sidebar: "#123456" },
    }),
  );
  await expect(page.getByText(/Ignored T3 Code colors · sidebar/)).toBeVisible();
  await expect(sampleBox(page)).toHaveCSS("background-color", "rgb(236, 239, 244)");
  await button(page, "Dark").click();
  await expect(sampleBox(page)).toHaveCSS("background-color", fjord);
  await expect(root(page)).toHaveCSS("background-color", stock);
  const exportLink = page.getByRole("link", { name: "Export" });
  const download = page.waitForEvent("download");
  await exportLink.click();
  const exported = await download;
  expect(exported.suggestedFilename()).toBe("palette.json");
  const target = await exported.path();
  const { readFile } = await import("node:fs/promises");
  expect(JSON.parse(await readFile(target, "utf8"))).toEqual(palette);
  await page.locator("input[type=file]").setInputFiles(target);
  await expect(page.getByText("2 of 16 personal")).toBeVisible();
  await page.getByLabel("Theme name").fill("Fjord revised");
  await page.getByText("More colors").click();
  await page.getByLabel("Text", { exact: true }).fill("#161C26");
  await expect(page.getByText(/text needs at least/)).toBeVisible();
  await expect(button(page, "Save appearance")).toBeDisabled();
  await expect(root(page)).toHaveCSS("background-color", stock);
  await button(page, "Reset Text").click();
  await expect(button(page, "Save appearance")).toBeEnabled();
  await button(page, "Light").click();
  await expect(page.getByLabel("Canvas", { exact: true })).toHaveValue("#ECEFF4");
});

test("personal variants, reset selections and confirmed removal are one account change", async ({
  page,
}) => {
  let settings = sample.saved.settings;
  await open(page, path, {
    "/themes": publicCatalog,
    [path]: (r) => {
      if (r.request().method() === "GET")
        return r.fulfill({
          json: { user: "lab", version: settings === sample.saved.settings ? 1 : 2, settings },
        });
      const post = r.request().postDataJSON();
      expect(post.version).toBe("1");
      settings = JSON.parse(post.settings);
      return r.fulfill({ json: { version: 2 } });
    },
  });
  await button(page, "Create").click();
  await page.getByLabel("Theme name").fill("Evergreen");
  await button(page, "Use for light").click();
  const id = await slot(page, "Light").inputValue();
  expect(id).toMatch(/^personal:[a-f0-9-]{36}$/);
  await expect(slot(page, "Dark").locator('option[value="' + id + '"]')).toHaveCount(0);
  await button(page, "Add dark variant").click();
  await button(page, "Use for dark").click();
  await expect(slot(page, "Dark")).toHaveValue(id);
  await button(page, "Reset selections").click();
  for (const m of ["Light", "Dark"]) await expect(slot(page, m)).toHaveValue("default");
  await expect(page.getByText("2 of 16 personal")).toBeVisible();
  await slot(page, "Dark").selectOption(sample.saved.settings.dark);
  await button(page, "Delete theme").press("Enter");
  await expect(button(page, "Keep theme")).toBeFocused();
  await button(page, "Keep theme").press("Enter");
  await expect(button(page, "Delete theme")).toBeFocused();
  await expect(slot(page, "Dark")).toHaveValue(sample.saved.settings.dark);
  await button(page, "Delete theme").click();
  await button(page, "Confirm delete").click();
  await expect(slot(page, "Dark")).toHaveValue("default");
  await button(page, "Save appearance").click();
  await expect(page.getByText(/latest saved appearance/)).toBeVisible();
  expect(settings.themes.map((t) => t.id)).toEqual([id]);
  expect(settings.light).toBe("default");
  expect(settings.dark).toBe("default");
});

test("local sign out waits for approval before dropping the appearance draft", async ({ page }) => {
  let requests = 0;
  await open(page, path, {
    "/themes": publicCatalog,
    [path]: saved,
    "/logout": (r) => {
      requests++;
      return r.fulfill({ json: fixtures.logout });
    },
  });
  await button(page, "Duplicate").click();
  await page.getByLabel("Theme name").fill("Unfinished");
  await button(page, "Sign out").click();
  await expect(button(page, "Keep editing")).toBeFocused();
  expect(requests).toBe(0);
  await button(page, "Keep editing").click();
  await expect(page.getByLabel("Theme name")).toHaveValue("Unfinished");
  await page.setViewportSize({ width: 320, height: 780 });
  await button(page, "Menu").click();
  await button(page, "Sign out").click();
  await fits(page);
  await button(page, "Discard and sign out").click();
  await expect(page.getByLabel("Username")).toBeVisible();
  expect(requests).toBe(1);
});

test("a session change drops private colors, drafts and late reads before the next identity is known", async ({
  page,
}) => {
  let user = "lab",
    requests = 0;
  let releaseSession!: () => void, releaseRead!: () => void;
  const sessionGate = new Promise<void>((resolve) => (releaseSession = resolve));
  const readGate = new Promise<void>((resolve) => (releaseRead = resolve));
  await open(page, path, {
    "/themes": publicCatalog,
    "/session": async (r) => {
      if (user === "alice") await sessionGate;
      await r.fulfill({ json: { ...fixtures.session, user } });
    },
    [path]: async (r) => {
      if (++requests === 2) {
        await readGate;
        return saved(r);
      }
      if (user === "lab") return saved(r);
      return r.fulfill({ json: { ...sample.initial, user } });
    },
  });
  await expect(root(page)).toHaveCSS("background-color", paper);
  await button(page, "Create").click();
  await page.getByLabel("Theme name").fill("Private draft");
  await invalidate(page);
  await expect.poll(() => requests).toBe(2);
  user = "alice";
  await invalidate(page, "session");
  await expect(page.getByText("Checking session")).toBeVisible();
  await expect(root(page)).toHaveCSS("background-color", stock);
  releaseSession();
  await expect(page.getByText("0 of 16 personal")).toBeVisible();
  releaseRead();
  await page.getByRole("radio", { name: "Dark" }).check();
  await expect(root(page)).toHaveCSS("background-color", harbor);
  await expect(page.getByText(/Private draft|Fjord/)).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Account for alice" })).toBeVisible();
});

test("rendered review keeps stock colors and honors explicit diff overrides independently of code", async ({
  page,
}) => {
  let custom = false;
  const colors = {
    diffAdded: "#FFFF99",
    diffAddedBackground: "#112233",
    diffRemoved: "#ffffff",
    diffRemovedBackground: "#551133",
    codeBackground: "#000000",
    codeForeground: "#cccccc",
  };
  const p = sample.saved.settings.themes[0]!;
  await open(page, pull, {
    "/themes": publicCatalog,
    [path]: (r) =>
      custom
        ? r.fulfill({
            json: {
              ...sample.saved,
              settings: {
                ...sample.saved.settings,
                themes: [{ ...p, palette: { ...p.palette, colors } }],
              },
            },
          })
        : initial(r),
  });
  await expect(root(page)).toHaveCSS("background-color", stock);
  await expect(page.locator("header")).toHaveCSS("background-color", "rgb(255, 255, 255)");
  await expect(root(page)).toHaveCSS("color", "rgb(23, 45, 64)");
  await expect(page.locator(".block.added").first()).toHaveCSS("color", "rgb(0, 99, 70)");
  await expect(page.locator(".block.removed").first()).toHaveCSS("color", "rgb(165, 40, 68)");
  for (const selector of [".block.added", ".block.removed", "header a.push"])
    await readable(page, selector);
  custom = true;
  await invalidate(page);
  await page.emulateMedia({ colorScheme: "dark" });
  await expect(root(page)).toHaveCSS("background-color", fjord);
  await expect(page.locator(".block.added").first()).toHaveCSS("color", "rgb(255, 255, 153)");
  await expect(page.locator(".block.removed").first()).toHaveCSS(
    "background-color",
    "rgb(85, 17, 51)",
  );
  await expect(page.locator(".diff .scroll")).toHaveCSS("background-color", "rgb(0, 0, 0)");
  for (const selector of [".block.added", ".block.removed", ".diff .scroll", "header a.push"])
    await readable(page, selector);
});
test("preview and recovery controls remain readable with unusual canvas and accent choices", async ({
  page,
}) => {
  await open(page, path, { "/themes": publicCatalog, [path]: initial });
  await button(page, "Create").click();
  await expect(page.getByLabel("Theme name")).toBeFocused();
  await page.getByLabel("Canvas", { exact: true }).fill("#777777");
  await page.getByLabel("Accent", { exact: true }).fill("#ffffff");
  await page.keyboard.press("Tab");
  await button(page, "Show context").focus();
  await expect(button(page, "Show context")).toHaveCSS("outline-style", "solid");
  for (const selector of [
    ".appearance-sample",
    ".appearance-sample .subtle",
    ".appearance-sample .primary",
    ".sample-warning",
    ".added",
    ".removed",
    ".sample-diff",
    ".appearance-save .primary",
  ])
    await readable(page, selector);
  await readable(page, ".appearance-sample .primary", true);
  await expect(root(page)).toHaveCSS("background-color", stock);
});

test("a failed post-save read keeps the preview locked and retries the read without a second write", async ({
  page,
}) => {
  let writes = 0,
    reads = 0;
  await open(page, path, {
    "/themes": publicCatalog,
    [path]: (r) => {
      if (r.request().method() === "POST") {
        writes++;
        return r.fulfill({ json: sample.ack });
      }
      if (++reads === 1) return initial(r);
      if (reads === 2) return failure(r, 503, "unavailable");
      if (reads === 3) return initial(r);
      return saved(r);
    },
  });
  await slot(page, "Light").selectOption("builtin:paper");
  await button(page, "Save appearance").click();
  await expect(page.getByText(/Save confirmed. Retry/)).toBeVisible();
  await expect(slot(page, "Light")).toHaveValue("builtin:paper");
  await expect(slot(page, "Light")).toBeDisabled();
  await expect(root(page)).toHaveCSS("background-color", stock);
  await button(page, "Retry").click();
  await expect(page.getByText(/latest appearance is unavailable/)).toBeVisible();
  await expect(root(page)).toHaveCSS("background-color", stock);
  await button(page, "Retry").click();
  await expect(slot(page, "Light")).toBeEnabled();
  await expect(root(page)).toHaveCSS("background-color", paper);
  expect(writes).toBe(1);
});
