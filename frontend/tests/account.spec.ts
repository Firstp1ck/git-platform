import { expect, test, type Page, type Route } from "@playwright/test";
import identity from "../../docs/fixtures/identity.json" with { type: "json" };
import fixtures from "../../docs/fixtures/responses.json" with { type: "json" };
import { capture, failure, open } from "./fixtures";

const tokens = "/account/tokens";
const secret = "fixture-only";
const label = (page: Page) => page.getByLabel("Current password", { exact: true });
function checkPost(route: Route, keys: string[]) {
  const data = route.request().postDataJSON();
  expect(Object.keys(data).sort()).toEqual(keys.sort());
  expect(data.password === secret).toBe(true);
  return data;
}
async function displayed(page: Page, value: string) {
  return page.evaluate(
    (value) => [...document.querySelectorAll("code")].some((el) => el.textContent === value),
    value,
  );
}

test("recovery validates before sending, handles throttling and a lost response, then returns to sign-in", async ({
  page,
}) => {
  let submits = 0;
  await open(page, "/login?next=%2Fnew", {
    "/session": (r) => r.fulfill({ json: fixtures.logout }),
    "/recover": (r) => {
      const data = checkPost(r, ["code", "username", "password"]);
      expect(data.code === identity.recovery.code && data.username === "lab").toBe(true);
      switch (++submits) {
        case 1:
          return r.fulfill({ status: 401, json: { code: "invalid_credentials", detail: secret } });
        case 2:
          return r.fulfill({
            status: 429,
            json: identity.limited,
            headers: { "Retry-After": "38" },
          });
        case 3:
          return r.abort();
        default:
          return r.fulfill({ json: identity.ack });
      }
    },
  });
  await page.getByText("Recover account").click();
  await expect(page.getByRole("heading", { name: "Recover account" })).toBeVisible();
  await page.getByLabel("Username").fill("lab");
  await page.getByLabel("Recovery code").fill(identity.recovery.code);
  const password = page.getByLabel("New password");
  await password.fill("short");
  const reset = page.getByText("Reset password");
  await reset.click();
  await expect(password).toBeFocused();
  expect(submits).toBe(0);
  await password.fill(secret);
  await reset.click();
  await expect(page.getByRole("alert")).toContainText("Check your username");
  await reset.click();
  await expect(page.getByRole("alert")).toContainText("38 seconds");
  await reset.click();
  await expect(page.getByRole("alert")).toContainText("new password before");
  expect(submits).toBe(3);
  await reset.click();
  await expect(page.getByText("Password changed")).toBeVisible();
  await page.getByRole("link", { name: "Sign in" }).click();
  await expect(page).toHaveURL("/login?next=%2Fnew");
  await expect(page.getByLabel("Password")).toHaveValue("");
  expect(submits).toBe(4);
});

test("Account handles changed membership, inline failures, one-time responses and copy fallback", async ({
  page,
}) => {
  let posts = 0,
    replacements = 0;
  let readOnly = false;
  await open(page, "/recover", {
    "/repos": (r) =>
      r.fulfill({ json: readOnly ? { items: [identity.downgraded_write_token] } : fixtures.repos }),
    [tokens]: (r) => {
      if (r.request().method() === "GET") return r.fulfill({ json: identity.tokens });
      const data = checkPost(r, ["password", "repo_id", "scope", "issuance_id"]);
      expect(data.repo_id).toBe("7");
      expect(data.scope).toBe(readOnly ? "read" : "write");
      expect(data.issuance_id).toMatch(/^[a-f0-9-]{36}$/);
      if (++posts === 1) return r.fulfill({ status: 403, json: identity.invalid_password });
      if (posts === 2) {
        readOnly = true;
        return failure(r, 404, "repository_not_found");
      }
      return r.fulfill({ json: { ...identity.created_token, issuance_id: data.issuance_id } });
    },
    "/account/recovery": (r) => {
      checkPost(r, ["password"]);
      if (++replacements === 1) return r.abort();
      return r.fulfill({ json: identity.recovery });
    },
  });
  await expect(page).toHaveURL("/account");
  await expect(page.getByText("#1 · account")).toBeVisible();
  const repo = page.getByLabel("Repository", { exact: true });
  await repo.selectOption("7");
  const scope = page.getByLabel("Scope");
  await scope.selectOption("write");
  await capture(page, "account");
  await page.setViewportSize({ width: 320, height: 780 });
  await capture(page, "account-phone");
  const submit = page.getByText("Create token", { exact: true });
  await label(page).fill(secret);
  await submit.click();
  await expect(page.getByRole("alert")).toContainText("current password");
  await expect(label(page)).toHaveValue("");
  await label(page).fill(secret);
  await submit.click();
  await expect(page.getByRole("alert")).toContainText("repository is unavailable");
  await expect(page.getByRole("heading", { name: "Account", exact: true })).toBeVisible();
  await repo.selectOption("7");
  await expect(scope.locator("option")).toHaveCount(1);
  await label(page).fill(secret);
  await submit.click();
  await expect.poll(() => displayed(page, identity.created_token.token)).toBe(true);
  await page.evaluate(() => Object.defineProperty(navigator, "clipboard", { value: undefined }));
  await page.getByRole("button", { name: "Copy token", exact: true }).click();
  await expect(page.getByText(/copy it manually/)).toBeVisible();
  await page.getByText("I’ve saved it").click();
  expect(await displayed(page, identity.created_token.token)).toBe(false);
  await page.getByText("New recovery code").click();
  const panel = page
    .locator("section")
    .filter({ has: page.getByRole("heading", { name: "Recovery code" }) });
  await panel.getByLabel("Current password").fill(secret);
  await page.getByText("Replace recovery code").click();
  await expect(page.getByRole("alert")).toContainText("previous code may be invalid");
  await panel.getByLabel("Current password").fill(secret);
  await page.getByText("Replace recovery code").click();
  await expect.poll(() => displayed(page, identity.recovery.code)).toBe(true);
  expect(
    await page.evaluate(
      () => location.search + JSON.stringify(localStorage) + JSON.stringify(sessionStorage),
    ),
  ).toBe("{}{}");
  await page.getByText("I’ve saved it").click();
  expect(await displayed(page, identity.recovery.code)).toBe(false);
  expect([posts, replacements]).toEqual([3, 2]);
});

test("an unseen token is identifiable across pages and revocable without membership", async ({
  page,
}) => {
  let issuer = "";
  let posts = 0,
    revoked = false;
  await open(page, "/account", {
    [tokens]: (r, q) => {
      if (r.request().method() === "GET")
        return r.fulfill({
          json:
            q.get("before") === "99"
              ? {
                  items: revoked
                    ? []
                    : [{ id: 12, repo_id: 321, issuance_id: issuer, scope: "read" }],
                  next: null,
                }
              : { items: [{ ...identity.tokens.items[0], id: 99 }], next: 99 },
        });
      const data = checkPost(r, ["password", "repo_id", "scope", "issuance_id"]);
      issuer = data.issuance_id;
      posts++;
      return r.abort();
    },
    [tokens + "/12/revoke"]: (r) => {
      checkPost(r, ["password"]);
      revoked = true;
      return r.fulfill({ json: identity.ack });
    },
  });
  await page.getByLabel("Repository", { exact: true }).selectOption("7");
  const id = await page.locator("form code").textContent();
  await label(page).fill(secret);
  await page.getByText("Create token").click();
  await expect(page.getByRole("alert")).toContainText("unconfirmed");
  await expect(page.getByRole("alert")).toContainText(issuer);
  expect(issuer).toBe(id);
  await page.getByText("Older").click();
  await expect(page.getByText("Repository #321")).toBeVisible();
  await expect(page.getByText("Matching issuance", { exact: false })).toBeVisible();
  await expect(page.getByRole("alert")).toContainText(issuer);
  await page.getByLabel("Revoke token #12").click();
  await label(page).fill(secret);
  await page.getByText("Confirm revocation").click();
  await expect(page.getByText("Token #12 revoked.")).toBeVisible();
  await expect(page.getByText("No older tokens.")).toBeVisible();
  await page.getByRole("link", { name: "Newest" }).click();
  await page.getByText("Start a new issuance").click();
  await expect(page.locator("form code")).not.toHaveText(issuer);
  expect(posts).toBe(1);
});

test("paging tokens rechecks membership before showing repository names", async ({ page }) => {
  let member = true;
  await open(page, "/account", {
    "/repos": (r) => r.fulfill({ json: member ? fixtures.repos : { items: [] } }),
    [tokens]: (r, q) =>
      r.fulfill({
        json: {
          items: [{ ...identity.tokens.items[0], id: q.has("before") ? 2 : 90 }],
          next: q.has("before") ? null : 90,
        },
      }),
  });
  const row = page.getByRole("article");
  await expect(row).toContainText("lab/relay");
  member = false;
  await page.getByRole("link", { name: "Older" }).click();
  await expect(page.getByLabel("Revoke token #2")).toBeVisible();
  await expect(row).toContainText("Repository #7");
  await expect(page.getByText("lab/relay", { exact: true })).toHaveCount(0);
  await expect(page.getByLabel("Repository", { exact: true })).toHaveCount(0);
});

test("paging after a downgrade submits the displayed read scope", async ({ page }) => {
  let canPush = true;
  let posted = "";
  await open(page, "/account", {
    "/repos": (r) =>
      r.fulfill({ json: canPush ? fixtures.repos : { items: [identity.downgraded_write_token] } }),
    [tokens]: (r) => {
      if (r.request().method() === "GET")
        return r.fulfill({ json: { ...identity.tokens, next: 1 } });
      const data = checkPost(r, ["password", "repo_id", "scope", "issuance_id"]);
      posted = data.scope;
      return r.fulfill({
        json: { ...identity.created_token, scope: "read", issuance_id: data.issuance_id },
      });
    },
  });
  await page.getByLabel("Repository", { exact: true }).selectOption("7");
  const scope = page.getByLabel("Scope");
  await scope.selectOption("write");
  canPush = false;
  await page.getByText("Older").click();
  await expect(scope.locator("option")).toHaveCount(1);
  await expect(scope).toHaveValue("read");
  await label(page).fill(secret);
  await page.getByText("Create token").click();
  await expect.poll(() => posted).not.toBe("");
  expect(posted).toBe("read");
});

test("Back during slow token paging cannot restore an old membership", async ({ page }) => {
  let stale = false;
  let release!: () => void;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  await open(page, "/account", {
    "/repos": async (r) => {
      if (stale) await gate;
      await r.fulfill({ json: stale ? { items: [] } : fixtures.repos });
    },
    [tokens]: async (r) => {
      if (stale) await gate;
      await r.fulfill({ json: { ...identity.tokens, next: 1 } });
    },
  });
  const name = page.getByRole("article").getByText("lab/relay");
  await expect(name).toBeVisible();
  stale = true;
  try {
    await page.getByText("Older").click();
    await expect(page.getByText(/Loading memberships/)).toBeVisible();
    await page.goBack();
    await expect(page).toHaveURL("/account");
    await expect(name).toHaveCount(0, { timeout: 1000 });
  } finally {
    release();
  }
  await expect(page.getByText("Repository #7")).toBeVisible();
});
