import { expect, test, type Page } from "@playwright/test";
import sample from "../../wiki/fixtures/tooling.json" with { type: "json" };
import fixtures from "../../wiki/fixtures/responses.json" with { type: "json" };
import collab from "../../wiki/fixtures/collaboration.json" with { type: "json" };
import { capture, failure, open, pull, repo } from "./fixtures";

test("file links report a moved branch with or without a line", async ({ page }) => {
  const file = new URL(sample.blob_link.url);
  file.searchParams.delete("line");
  await page.setViewportSize({ width: 320, height: 800 });
  await open(page, file.href, {
    [repo + "/blob"]: (r) => r.fulfill({ json: { ...fixtures.blob, oid: "b".repeat(40) } }),
  });
  const warning = page.getByRole("status").filter({ hasText: /branch moved/i });
  await expect(warning).toBeVisible();
  await expect(page.getByRole("region")).toContainText("after");
  await capture(page, "tooling-moved");
  await page.goto(sample.blob_link.url);
  await expect(warning).toBeVisible();
  await expect(page.locator("mark")).toHaveCount(0);
  await page.goto(repo + "?ref=fix%2Fhttp&oid=" + "a".repeat(40));
  await expect(warning).toBeVisible();
  await expect(page.getByRole("link", { name: "notes.txt" })).toBeVisible();
});

test("a pinned directory removed by a push reports the changed revision", async ({ page }) => {
  const link = repo + "?ref=fix%2Fhttp&path=old&oid=" + "a".repeat(40);
  let checks = 0;
  await open(page, link, {
    [repo + "/branches"]: (route) =>
      route.fulfill({
        json: { items: [{ name: "fix/http", oid: (checks++ ? "b" : "a").repeat(40) }] },
      }),
    [repo + "/tree"]: (route) => failure(route, 404, "path_not_found"),
  });
  await expect(page.getByRole("alert")).toContainText("The branch moved and this path is missing.");
  expect(checks).toBe(2);
  await expect(page.getByRole("link", { name: "Branch root" })).toHaveAttribute(
    "href",
    repo + "?ref=fix%2Fhttp&path=&view=tree",
  );
});

test("a missing push source stays selected until the writer chooses a replacement", async ({
  page,
}) => {
  const other = { name: "other", oid: fixtures.blob.oid };
  await open(page, sample.push.new_pull, {
    [repo + "/branches"]: (r) =>
      r.fulfill({ json: { items: [fixtures.branches.items[0], other] } }),
  });
  const from = page.getByLabel("From", { exact: true });
  const submit = page.getByRole("button", { name: "Create pull request" });
  await expect(from).toHaveValue(sample.push.branch);
  await expect(page.getByRole("alert")).toContainText("fix/http");
  await expect(submit).toBeDisabled();
  await page.getByLabel("Title").fill("Draft");
  await capture(page, "tooling-missing");
  await from.selectOption("other");
  await expect(page.getByRole("alert")).toHaveCount(0);
  await expect(page.getByLabel("Title")).toHaveValue("Draft");
  await expect(submit).toBeEnabled();
});

async function signIn(page: Page, link: string) {
  await expect(page.getByLabel("Username")).toBeVisible();
  expect(new URL(page.url()).searchParams.get("next")).toBe(
    link.slice(sample.status.origin.length),
  );
  await page.getByLabel("Username").fill("lab");
  await page.getByLabel("Password").fill("fixture-only");
  await page.getByRole("button", { name: "Sign in" }).press("Enter");
  await expect(page).toHaveURL(link);
}

test("private file returns to its encoded path and line, a verified push preselects both branches", async ({
  page,
}) => {
  let signed = false;
  const link = sample.blob_link.url.replace("notes.txt", "dir%2F%CE%B1+%26%23%2B%25%3F.txt");
  await page.setViewportSize({ width: 375, height: 800 });
  await open(page, link, {
    "/session": (r) => r.fulfill({ json: signed ? fixtures.session : fixtures.logout }),
    "/login": (r) => {
      signed = true;
      return r.fulfill({ json: fixtures.session });
    },
    [repo]: (r) => (signed ? r.fulfill({ json: fixtures.repo }) : failure(r, 401, "auth_required")),
    [repo + "/blob"]: (r, q) => {
      expect(q.get("path")).toBe("dir/α &#+%?.txt");
      expect(q.get("ref")).toBe("fix/http");
      return r.fulfill({ json: fixtures.blob });
    },
  });
  await signIn(page, link);
  await expect(page.locator("mark#L2")).toHaveText("after");
  await expect(page.getByLabel("Branch", { exact: true })).toHaveValue("fix/http");
  await page.goto(sample.push.new_pull);
  await expect(page.getByLabel("From", { exact: true })).toHaveValue("fix/http");
  await expect(page.getByLabel("Into", { exact: true })).toHaveValue("main");
  await page.goBack();
  await expect(page.locator("mark#L2")).toHaveText("after");
});

test("a private thread returns to Discussion on a legacy host and checkout uses the current PR", async ({
  page,
}) => {
  let signed = false;
  const thread = { ...collab.created_thread, id: 9 };
  await open(page, sample.browse.url, {
    "/session": (r) => r.fulfill({ json: fixtures.logout }),
    "/login": (r) => {
      signed = true;
      return r.fulfill({ json: fixtures.session });
    },
    [repo]: (r) =>
      signed ? r.fulfill({ json: fixtures.repo }) : failure(r, 404, "repository_not_found"),
    [pull]: (r) => r.fulfill({ json: { ...fixtures.detail, state: undefined } }),
    [pull + "/threads"]: (r) => r.fulfill({ json: { items: [thread] } }),
    [pull + "/automation"]: (r) => failure(r, 404, "not_found"),
  });
  await signIn(page, sample.browse.url);
  await expect(page.locator(".targeted")).toBeFocused();
  await expect(page.locator(".targeted")).toContainText(thread.body);
  await page.getByText("Check out with gp", { exact: true }).press("Enter");
  await page.keyboard.press("Tab");
  const copy = page.getByRole("button", { name: "Copy PR checkout command" });
  await expect(copy).toBeFocused();
  await expect(page.getByText(/gp auth status/)).toBeVisible();
  await expect(page.getByText(/detached HEAD/)).toBeVisible();
  await capture(page, "tooling-review");
  await page.evaluate(() => {
    document.body.style.zoom = "200%";
    Object.defineProperty(navigator, "clipboard", { value: undefined });
  });
  await copy.press("Enter");
  await expect(page.getByText(/copy it manually/)).toBeVisible();
  expect(await page.evaluate(() => getSelection()?.toString())).toBe(
    "env -u GIT_PLATFORM_HTTPS_ORIGIN GIT_PLATFORM_URL='http://127.0.0.1:8000' python3.13 cli/gp.py pr checkout '7' '42' './repo-7-pr-42'",
  );
  await capture(page, "tooling-zoom");
});

test("copy waits for the clipboard, and keyboard users can select the exact gp and Git commands on denial", async ({
  page,
}) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await open(page, repo);
  await page.evaluate(() => {
    const writes: string[] = [];
    Reflect.set(window, "writes", writes);
    Object.defineProperty(navigator, "clipboard", {
      value: {
        async writeText(value: string) {
          writes.push(value);
          if (writes.length > 1) throw new Error("denied");
          await new Promise<void>((resolve) => Reflect.set(window, "finishCopy", resolve));
        },
      },
    });
  });
  await page.getByText("Clone with gp", { exact: true }).press("Space");
  await page.keyboard.press("Tab");
  const copy = page.getByRole("button", { name: "Copy gp clone command" });
  await expect(copy).toBeFocused();
  await capture(page, "tooling-clone");
  await page.keyboard.press("Enter");
  await expect(copy).toBeDisabled();
  await expect(page.getByText("Copying…", { exact: true })).toHaveCount(1);
  await page.keyboard.press("Enter");
  await expect(page.getByText("Copied", { exact: true })).toHaveCount(0);
  await page.evaluate(() => Reflect.get(window, "finishCopy")());
  const command =
    "env -u GIT_PLATFORM_HTTPS_ORIGIN GIT_PLATFORM_URL='http://127.0.0.1:8000' python3.13 cli/gp.py repo clone '7' './repo-7'";
  await expect(page.getByText("Copied", { exact: true })).toHaveCount(1);
  expect(await page.evaluate(() => Reflect.get(window, "writes"))).toEqual([command]);
  await page.setViewportSize({ width: 320, height: 800 });
  await copy.press("Enter");
  await expect(page.getByText(/copy it manually/)).toBeVisible();
  await expect(page.getByText(command, { exact: true })).toBeFocused();
  expect(await page.evaluate(() => getSelection()?.toString())).toBe(command);
  await capture(page, "tooling-clone-phone");
  for (const [label, value] of [
    ["clone command", "git clone " + fixtures.repo.clone_url],
    ["clone URL", fixtures.repo.clone_url],
  ] as const) {
    await page.getByRole("button", { name: "Copy " + label, exact: true }).press("Enter");
    await expect(page.getByText(value, { exact: true })).toBeFocused();
    expect(await page.evaluate(() => getSelection()?.toString())).toBe(value);
  }
});

for (const guest of [true, false]) {
  test(
    "public gp commands pin the actual HTTPS host for a " + (guest ? "guest" : "signed-in visitor"),
    async ({ page }) => {
      const host = "https://git.example.org:8443";
      const prefix =
        "env -u GIT_PLATFORM_URL GIT_PLATFORM_HTTPS_ORIGIN='https://git.example.org:8443' python3.13 cli/gp.py " +
        (guest ? "--anonymous " : "");
      await page.setViewportSize({ width: 375, height: 812 });
      await page.emulateMedia({ reducedMotion: "reduce" });
      await open(page, host + repo, {
        "/session": (r) => r.fulfill({ json: guest ? fixtures.logout : fixtures.session }),
        [repo]: (r) =>
          r.fulfill({
            json: {
              ...fixtures.repo,
              visibility: "public",
              role: "visitor",
              can_push: false,
              can_administer: false,
              can_collaborate: false,
            },
          }),
      });
      await expect(page.getByRole("alert")).toContainText("Git URL");
      await expect(page.getByLabel("Copy clone command")).toHaveCount(0);
      await page.getByText("Clone with gp", { exact: true }).click();
      await expect(
        page.getByText(prefix + "repo clone '7' './repo-7'", { exact: true }),
      ).toBeVisible();
      await page.goto(host + pull);
      await page.getByText("Check out with gp", { exact: true }).click();
      await expect(
        page.getByText(prefix + "pr checkout '7' '42' './repo-7-pr-42'", { exact: true }),
      ).toBeVisible();
      await expect(page.getByRole("region", { name: "Patch for notes.txt" })).toContainText(
        "+after",
      );
      if (guest) {
        await page.evaluate(() =>
          document.querySelector(".checkout")?.scrollIntoView({ block: "center" }),
        );
        await capture(page, "tooling-guest-phone");
      }
    },
  );
}

test("unsupported HTTP hosts explain how to reopen the page and keep Git available", async ({
  page,
}) => {
  const host = "http://localhost:8000";
  await open(page, host + repo, {
    [repo]: (r) =>
      r.fulfill({ json: { ...fixtures.repo, clone_url: host + "/git/lab/relay.git" } }),
  });
  await expect(page.getByLabel("Copy clone URL")).toBeVisible();
  await page.getByText("Clone with gp", { exact: true }).click();
  await expect(page.getByText(/trusted HTTPS domain/)).toBeVisible();
  await expect(page.getByText(/cli\/gp.py/)).toHaveCount(0);
  await page.goto(host + pull);
  await page.getByText("Check out with gp", { exact: true }).click();
  await expect(page.getByText(/trusted HTTPS domain/)).toBeVisible();
  await expect(page.getByText(/cli\/gp.py/)).toHaveCount(0);
});
