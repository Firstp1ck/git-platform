import { expect, test } from "@playwright/test";
import identity from "../../wiki/fixtures/identity.json" with { type: "json" };
import collab from "../../wiki/fixtures/collaboration.json" with { type: "json" };
import fixtures from "../../wiki/fixtures/responses.json" with { type: "json" };
import { capture, discussion, failure, open, pull, repo } from "./fixtures";

const guest = { ...identity.explore.items[0]!, id: 7 };
const authorThread = { items: [{ ...collab.created_thread, author: "lab" }] };

for (const [kind, access] of [
  ["guest", guest],
  ["read token", identity.read_token],
] as const) {
  test(kind + " can inspect a thread but cannot act even as its author", async ({ page }) => {
    await open(page, discussion + "&thread=5", {
      "/session": (route) =>
        route.fulfill({ json: kind === "guest" ? fixtures.logout : fixtures.session }),
      [repo]: (route) => route.fulfill({ json: access }),
      [pull + "/threads"]: (route) => route.fulfill({ json: authorThread }),
    });
    await expect(page.getByText(collab.created_thread.body)).toBeVisible();
    await expect(
      page.getByRole("button", { name: /Reply|Resolve thread|Post comment|Request access/ }),
    ).toHaveCount(0);
    await page.getByText(/Changed files/).click();
    await expect(page.getByRole("region")).toContainText("+after");
    await expect(page.getByText("Discuss line")).toHaveCount(0);
    await expect(page.locator(".selectable")).toHaveCount(0);
    await page.getByRole("link", { name: "Issues", exact: true }).click();
    await expect(page.getByText(/Clarify retry/)).toBeVisible();
    await expect(page.getByText("New issue")).toHaveCount(0);
    await page.getByText(/Clarify retry/).click();
    await expect(page.getByText(collab.issue.body)).toBeVisible();
    await expect(page.getByLabel("Comment")).toHaveCount(0);
  });
}

test("guest Explore, Back, sign-in and a retryable reader request preserve the direct link", async ({
  page,
}) => {
  let signed = false;
  const requests: string[] = [];
  const list = "/explore";
  const older = "/repos/7";
  await open(page, "/", {
    "/session": (r) => r.fulfill({ json: fixtures.logout }),
    "/login": (r) => {
      signed = true;
      return r.fulfill({ json: fixtures.session });
    },
    [list]: (r, q) =>
      r.fulfill({
        json: signed
          ? identity.member_explore
          : q.has("before")
            ? { items: [guest], next: null }
            : { ...identity.explore, next: 8 },
      }),
    [repo]: (r) => r.fulfill({ json: signed ? { ...guest, can_request_access: true } : guest }),
    [repo + "/requests"]: (r) => {
      const body = r.request().postDataJSON();
      expect(Object.keys(body)).toEqual(["request_id"]);
      requests.push(body.request_id);
      return requests.length === 1 ? r.abort() : r.fulfill({ json: identity.ack });
    },
    "/logout": (r) => r.fulfill({ json: fixtures.logout }),
  });
  await page.getByRole("link", { name: "Explore" }).click();
  await expect(page.getByRole("link", { name: /example.*visitor/ })).toHaveAttribute(
    "href",
    "/repos/8",
  );
  await capture(page, "explore");
  await page.getByText("Older").click();
  await expect(page.getByText("Newest")).toBeVisible();
  const link = page.getByRole("link", { name: /example.*visitor/ });
  await expect(link).toHaveAttribute("href", older);
  await link.click();
  await expect(page.getByText("notes.txt")).toBeVisible();
  await expect(page.getByText("New pull request")).toHaveCount(0);
  await page.goBack();
  await expect(page).toHaveURL("/explore?before=8");
  await page.goForward();
  await page.getByText("notes.txt").click();
  await expect(page.getByRole("region")).toContainText("after");
  const previous = page.url();
  await page.getByRole("link", { name: "Sign in" }).click();
  await page.getByLabel("Username").fill("lab");
  await page.getByLabel("Password").fill("fixture-only");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(previous);
  await page.getByText("Request access").click();
  await page.getByText("Retry request").click();
  await expect(page.getByText(/Reader access requested/)).toBeVisible();
  expect(requests).toEqual([expect.any(String), requests[0]]);
  await page.getByText("Request again").click();
  await expect(page.getByText(/Reader access requested/)).toBeVisible();
  expect(requests).toHaveLength(3);
  expect(requests[2]).not.toBe(requests[0]);
  await page.getByRole("link", { name: "Explore", exact: true }).click();
  await expect(page.getByRole("link", { name: /example.*writer/ })).toBeVisible();
  await page.getByText("Sign out").click();
  await expect(page).toHaveURL("/login");
});

test("protected routes and a private repository return locally, invalid credentials stay on the form", async ({
  page,
}) => {
  let logged = false;
  let attempts = 0;
  const url = discussion + "&thread=5";
  await open(page, "/account", {
    "/session": (r) => r.fulfill({ json: fixtures.logout }),
    [repo]: (r) => (logged ? r.fulfill({ json: fixtures.repo }) : failure(r, 401, "auth_required")),
    [pull + "/threads"]: (r) => r.fulfill({ json: authorThread }),
    "/login": (r) => {
      if (++attempts === 1) return failure(r, 401, "invalid_credentials");
      logged = true;
      return r.fulfill({ json: fixtures.session });
    },
  });
  for (const path of ["/account", "/notifications?state=done&before=27", "/new", url]) {
    if (path !== "/account") await page.goto(path);
    await expect(page).toHaveURL("/login?next=" + encodeURIComponent(path));
  }
  await expect(page.getByText(/Repository unavailable/)).toHaveCount(0);
  await page.getByLabel("Username").fill("lab");
  await page.getByLabel("Password").fill("fixture-only");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("alert")).toContainText("Check your username");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(url);
  await expect(page.getByText(collab.created_thread.body)).toBeVisible();
});

test("a guest loses an open thread when a nested read is denied after unpublishing", async ({
  page,
}) => {
  let hidden = false;
  const url = discussion + "&thread=5";
  await open(page, url, {
    "/session": (r) => r.fulfill({ json: fixtures.logout }),
    [repo]: (r) => r.fulfill({ json: guest }),
    [pull + "/threads"]: (r) =>
      hidden ? failure(r, 401, "auth_required") : r.fulfill({ json: authorThread }),
  });
  await expect(page.getByText(collab.created_thread.body)).toBeVisible();
  hidden = true;
  await page.getByText("Refresh comparison").click();
  await expect(page).toHaveURL("/login?next=" + encodeURIComponent(url));
  await expect(page.getByText(collab.created_thread.body)).toHaveCount(0);
  await expect(page.getByText(fixtures.detail.title)).toHaveCount(0);
  await expect(page.getByLabel("Username")).toBeVisible();
});

test("a delayed permission refresh protects drafts, a public downgrade clears all attempts", async ({
  page,
}) => {
  let state = "member";
  let release!: () => void;
  const wait = new Promise<void>((resolve) => {
    release = resolve;
  });
  await open(page, discussion + "&thread=5", {
    [repo]: async (r) => {
      if (state === "failed") {
        await wait;
        return failure(r, 503, "service_unavailable");
      }
      await r.fulfill({
        json: state === "visitor" ? { ...guest, can_request_access: true } : fixtures.repo,
      });
    },
    [pull + "/threads"]: (r) => r.fulfill({ json: authorThread }),
    [pull + "/comments"]: (r) => r.abort(),
  });
  await page.getByText("Reply", { exact: true }).click();
  const reply = page.getByLabel(/Reply to thread/);
  await reply.fill("old private reply");
  const field = page.getByLabel("Comment", { exact: true });
  await field.fill("old private draft");
  await page.getByText("Post comment").click();
  await expect(page.getByText("Retry comment")).toBeVisible();
  const refresh = page.getByText("Refresh comparison");
  state = "failed";
  await refresh.click();
  try {
    await expect(page.getByText("Checking permissions…")).toBeVisible();
    await expect(
      page.getByRole("button", { name: /Retry comment|Post reply|Resolve thread/ }),
    ).toHaveCount(0);
  } finally {
    release();
  }
  await expect(page.getByRole("alert").filter({ hasText: "refresh permissions" })).toBeVisible();
  await expect(page.getByText("Retry comment")).toHaveCount(0);
  state = "member";
  await page.getByRole("button", { name: "Retry", exact: true }).click();
  await expect(reply).toHaveValue("old private reply");
  await expect(field).toHaveValue("old private draft");
  await expect(page.getByText("Retry comment")).toBeVisible();
  state = "visitor";
  await refresh.click();
  await expect(page.getByText("Request access")).toBeVisible();
  await expect(page.getByText(collab.created_thread.body)).toBeVisible();
  await expect(
    page.getByRole("button", { name: /Retry comment|Reply|Resolve thread/ }),
  ).toHaveCount(0);
  await expect(page.getByText(/result is uncertain/)).toHaveCount(0);
  state = "member";
  await page.getByLabel("Refresh access").click();
  await expect(field).toHaveValue("");
  await page.getByText("Reply", { exact: true }).click();
  await expect(reply).toHaveValue("");
});

test("guest routes do not fetch owner settings or expose write forms", async ({ page }) => {
  await open(page, repo + "/settings", {
    "/session": (r) => r.fulfill({ json: fixtures.logout }),
    [repo]: (r) => r.fulfill({ json: guest }),
  });
  await expect(page.getByText(/Only the owner/)).toBeVisible();
  for (const path of ["/issues/new", "/pulls/new"]) {
    await page.goto(repo + path);
    await expect(page.getByRole("link", { name: /Back to/ })).toBeVisible();
    await expect(page.getByLabel("Title")).toHaveCount(0);
  }
});

test("returning from a large preview after guest access loss cannot recover old excerpts", async ({
  page,
}) => {
  let hidden = false;
  let moved = false;
  const search = repo + "/search?ref=main&q=after";
  await open(page, search, {
    "/session": (r) => r.fulfill({ json: fixtures.logout }),
    [repo]: (r) => (hidden ? failure(r, 401, "auth_required") : r.fulfill({ json: guest })),
    [repo + "/search"]: (r) =>
      r.fulfill({ json: moved ? { oid: "a".repeat(40), items: [] } : collab.search }),
    [repo + "/blob"]: (r) =>
      r.fulfill({ json: { oid: collab.search.oid, kind: "too_large", text: null } }),
  });
  await page.getByRole("link", { name: /notes.txt/ }).click();
  await page.getByText("Back to search results").click();
  moved = true;
  await page.getByText("Refresh branches").click();
  await page.getByRole("button", { name: "Search", exact: true }).click();
  await expect(page.getByText("Original match", { exact: true })).toBeVisible();
  const target = page.url();
  hidden = true;
  await page.getByText("Refresh branches").click();
  await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
  await expect(page.getByText("Original match", { exact: true })).toHaveCount(0);
  expect(new URL(page.url()).searchParams.get("next")).toBe(
    target.slice(new URL(target).origin.length),
  );
  hidden = false;
  await page.goBack();
  await expect(page.getByText("Back to search results")).toBeVisible();
  await page.getByText("Back to search results").click();
  await expect(page.getByText("No matches", { exact: true })).toBeVisible();
  await expect(page.getByText("Original match", { exact: true })).toHaveCount(0);
});

test("denial after a visitor request was approved rechecks membership", async ({ page }) => {
  let approved = false;
  await open(page, repo + "/issues", {
    [repo]: (r) =>
      r.fulfill({
        json: approved ? identity.downgraded_write_token : { ...guest, can_request_access: true },
      }),
    [repo + "/requests"]: (r) => {
      approved = true;
      return failure(r, 403, "forbidden");
    },
  });
  await page.getByText("Request access").click();
  await expect(page.getByText("New issue")).toBeVisible();
  await expect(page.getByText("Request access")).toHaveCount(0);
});

test("an unconfirmed permission check hides a pull draft and retry restores it", async ({
  page,
}) => {
  let failed = false;
  await open(page, repo + "/pulls/new", {
    [repo]: (r) =>
      failed ? failure(r, 503, "service_unavailable") : r.fulfill({ json: fixtures.repo }),
  });
  const title = page.getByLabel("Title");
  await title.fill("Preserve this change");
  failed = true;
  await page.getByLabel("Refresh access").click();
  await expect(page.getByText(/Could not refresh permissions/)).toBeVisible();
  await expect(title).toBeHidden();
  failed = false;
  await page.getByRole("button", { name: "Retry", exact: true }).click();
  await expect(title).toBeVisible();
  await expect(title).toHaveValue("Preserve this change");
});
