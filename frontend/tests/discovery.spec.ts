import { expect, test, type Route } from "@playwright/test";
import d from "../../wiki/fixtures/discovery.json" with { type: "json" };
import identity from "../../wiki/fixtures/identity.json" with { type: "json" };
import fixtures from "../../wiki/fixtures/responses.json" with { type: "json" };
import { open, repo, capture, fits, failure } from "./fixtures";

const root = "/repos/8";
const fork = "/repos/9";
const alex = { ...fixtures.session, user: "alex" };
const send = (json: unknown) => (r: Route) => r.fulfill({ json });
const account = {
  "/session": send(alex),
  "/people/alex": send(d.profile),
  "/account/tokens": send(identity.tokens),
  "/account/forks": send(d.pending_forks),
};
const source = {
  "/session": send(alex),
  [root]: send(identity.signed_in_visitor),
  [root + "/social"]: send(d.social),
  [root + "/branches"]: send({ items: [] }),
};
const copy = {
  [fork]: send(d.profile_repos.items[0]),
  [fork + "/social"]: send(d.fork_social),
  [fork + "/branches"]: send({ items: [] }),
};

test("issue authors, independent profile pages, Activity and Starred at 320px", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 740 });
  await open(page, repo + "/issues", {
    "/people/alex": send(d.profile),
    "/people/alex/repos": (r, q) =>
      r.fulfill({
        json: q.has("before") ? { items: [], next: null } : { ...d.profile_repos, next: 9 },
      }),
    "/people/alex/activity": (r, q) =>
      r.fulfill({ json: q.has("before") ? { items: [], next: null } : { ...d.activity, next: 7 } }),
    "/activity": send(d.activity),
    "/starred": send(d.profile_repos),
  });
  await expect(page.getByRole("link", { name: /Clarify retry/ })).toHaveAttribute(
    "href",
    repo + "/issues/1",
  );
  await page.getByRole("link", { name: "alex" }).click();
  await expect(page.getByText(d.profile.bio)).toBeVisible();
  await page.getByText("Older").click();
  await page.getByText("Activity (2)").click();
  await expect(page.getByRole("link", { name: /Honor Retry/ })).toHaveAttribute(
    "href",
    root + "/pulls/1?tab=discussion&thread=5",
  );
  await capture(page, "profile-phone");
  await page.getByText("Older").click();
  await page.getByText("Repositories (1)").click();
  await expect(page.getByText(/No visible repositories/)).toBeVisible();
  await page.getByText("Activity (2)").click();
  await expect(page.getByText(/No visible activity/)).toBeVisible();
  const menu = page.getByRole("button", { name: "Menu" });
  await menu.press("Enter");
  await page.keyboard.press("Tab");
  const activity = page.getByRole("link", { name: "Activity", exact: true });
  await expect(activity).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(menu).toBeFocused();
  await menu.press("Enter");
  await activity.click();
  await expect(menu).toHaveAccessibleName("Activity, Menu");
  await expect(page.getByText(/Check retry behavior/)).toBeVisible();
  await expect(page.getByRole("button", { name: "Done" })).toHaveCount(0);
  await menu.click();
  await page.getByRole("link", { name: "Starred" }).click();
  await expect(page.getByRole("link", { name: /example.*owner/ })).toHaveAttribute("href", fork);
  await fits(page);
});

test("Explore preserves punctuation and literal spaces across pages, resets cursor on edit", async ({
  page,
}) => {
  await open(page, "/explore", {
    "/session": send(fixtures.logout),
    "/explore": (r, q) =>
      r.fulfill({
        json: q.has("before") ? { items: [], next: null } : { ...identity.explore, next: 8 },
      }),
  });
  await page.getByLabel("Owner or repository name").fill(" a+b? ");
  await page.getByLabel("Kind").selectOption("fork");
  await page.getByText("Filter", { exact: true }).click();
  await page.getByText("Older").click();
  await expect(page).toHaveURL("/explore?q=+a%2Bb%3F+&kind=fork&before=8");
  await expect(page.getByText("No older public repositories")).toBeVisible();
  await page.getByLabel("Owner or repository name").fill("example");
  await page.getByText("Filter", { exact: true }).click();
  await expect(page).toHaveURL("/explore?q=example&kind=fork");
  await expect(page.getByRole("link", { name: /example.*visitor/ })).toBeVisible();
  await page.goBack();
  await expect(page.getByLabel("Owner or repository name")).toHaveValue(" a+b? ");
  await page.goForward();
  await expect(page.getByLabel("Owner or repository name")).toHaveValue("example");
  await page.getByText("Clear filters").click();
  await expect(page).toHaveURL("/explore");
  await page.getByText("Search code").click();
  await expect(page).toHaveURL("/search/code");
});

test("visitor star, private fork retry and hidden upstream on a still-readable fork", async ({
  page,
}) => {
  let hidden = false,
    starred = false;
  const attempts: unknown[] = [];
  await open(page, "/r/lab/old-name", {
    ...source,
    ...copy,
    "/resolve/lab/old-name": send(identity.signed_in_visitor),
    [root + "/social"]: (r) =>
      r.fulfill({ json: { ...d.social, starred, stars: Number(starred) } }),
    [root + "/star"]: (r) => {
      const body = r.request().postDataJSON();
      expect(body.state).toBe(starred ? "unstarred" : "starred");
      starred = !starred;
      return r.fulfill({ json: identity.ack });
    },
    [root + "/forks"]: (r) => {
      attempts.push(r.request().postDataJSON());
      return attempts.length === 1
        ? r.fulfill({ status: 503, json: d.fork_busy })
        : r.fulfill({ json: d.fork_created });
    },
    [fork + "/social"]: (r) => r.fulfill({ json: hidden ? d.hidden_source : d.fork_social }),
  });
  await expect(page).toHaveURL(root);
  await expect(page.getByRole("link", { name: /Stargazers/ })).toHaveCount(0);
  await expect(page.getByText(/Members can see/)).toBeVisible();
  await page.getByRole("button", { name: "Star", exact: true }).click();
  await expect(page.getByText("1 star")).toBeVisible();
  await page.getByRole("button", { name: "Unstar" }).click();
  await expect(page.getByText("0 stars")).toBeVisible();
  await page.getByRole("button", { name: "Fork", exact: true }).click();
  await expect(page.getByText("Private fork · alex/example")).toBeVisible();
  await page.setViewportSize({ width: 375, height: 760 });
  await capture(page, "fork-phone");
  await page.getByText("Create private fork").click();
  await page.getByText("Retry fork", { exact: true }).click();
  await expect(page).toHaveURL(fork);
  expect(attempts).toEqual([{ name: "example", request_id: expect.any(String) }, attempts[0]]);
  await expect(page.getByText(/git clone http/)).toContainText("/alex/example.git");
  await expect(page.getByText(/remote add upstream/)).toContainText("/lab/example.git");
  hidden = true;
  await page.getByLabel("Refresh access").click();
  await expect(page.getByText(/remote add upstream|Forked from/)).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Star", exact: true })).toBeVisible();
  await expect(page.getByText(/lab\/example/)).toHaveCount(0);
});

test("scoped social and member-only stargazers are removed on downgrade", async ({ page }) => {
  let member = true;
  await open(page, root, {
    ...source,
    [root]: (r) => r.fulfill({ json: member ? d.scoped_resolve : d.guest_resolve }),
    [root + "/social"]: send(d.scoped_social),
    [root + "/stargazers"]: send(d.stargazers),
  });
  await expect(page.getByText("Starred", { exact: true }).last()).toBeVisible();
  await expect(page.getByRole("button", { name: /Star|Fork/i })).toHaveCount(0);
  await page.getByRole("link", { name: /Stargazers/ }).click();
  await expect(page.getByRole("link", { name: "alex", exact: true })).toBeVisible();
  member = false;
  await page.getByLabel("Refresh access").click();
  await expect(page.getByText(/Only members/)).toBeVisible();
  await expect(page.getByRole("link", { name: /Stargazers|^alex$/ })).toHaveCount(0);
});

test("rename confirms permanent aliases and displays the canonical clone command", async ({
  page,
}) => {
  let name = "relay";
  await open(page, repo + "/settings", {
    [repo]: (r) =>
      r.fulfill({
        json: { ...fixtures.repo, name, clone_url: fixtures.repo.clone_url.replace("relay", name) },
      }),
    [repo + "/audit"]: send(identity.audit),
    [repo + "/access"]: send(identity.access),
    [repo + "/rename"]: (r) => {
      const body = r.request().postDataJSON();
      if (body.name === "taken") return failure(r, 409, "repo_exists");
      name = body.name;
      return r.fulfill({ json: identity.ack });
    },
  });
  const field = page.getByLabel("New repository name");
  await field.fill("taken");
  await field.press("Enter");
  await expect(page.getByText(/permanently reserved/)).toContainText("lab/relay to lab/taken");
  await page.getByText("Confirm rename").click();
  await expect(page.getByRole("alert")).toContainText("repo_exists");
  await expect(field).toHaveValue("taken");
  await field.fill("relay-core");
  await field.press("Enter");
  await page.getByText("Confirm rename").click();
  await expect(page.getByRole("link", { name: "relay-core" })).toBeVisible();
  await page.getByRole("link", { name: "Code", exact: true }).click();
  await expect(page.getByText(/git clone http/)).toContainText("/relay-core.git");
});

test("Account loads and clears a bio, keeps ordinary errors and independent fork and token pages", async ({
  page,
}) => {
  let bio = d.profile.bio;
  const writes: unknown[] = [];
  await open(page, "/account", {
    ...account,
    "/people/alex": (r) => r.fulfill({ json: { ...d.profile, bio } }),
    "/account/profile": (r) => {
      const body = r.request().postDataJSON();
      writes.push(body);
      if (writes.length === 1) return failure(r, 409, "request_id_conflict");
      if (writes.length === 2) return r.abort();
      bio = body.bio;
      return r.fulfill({ json: identity.ack });
    },
    "/account/tokens": (r, q) =>
      r.fulfill({ json: { ...identity.tokens, next: q.has("before") ? null : 5 } }),
    "/account/forks": (r, q) =>
      r.fulfill({
        json: q.has("before") ? { items: [], next: null } : { ...d.pending_forks, next: 20 },
      }),
  });
  const field = page.getByRole("textbox", { name: "Biography" });
  await expect(field).toHaveValue(bio);
  await field.fill("🟣".repeat(501));
  await expect(page.getByText("Save biography")).toBeDisabled();
  await field.fill("");
  await page.getByText("Save biography").click();
  await expect(page.getByRole("alert")).toContainText("request_id_conflict");
  await page.getByText("Save biography").click();
  await page.getByText("Retry biography").click();
  await expect(page.getByText(/Biography saved/)).toBeVisible();
  expect(writes[2]).toEqual(writes[1]);
  expect(bio).toBe("");
  const forks = page.getByRole("navigation", { name: "Pending fork pages" });
  const tokens = page.getByRole("navigation", { name: "Token pages" });
  await forks.getByText("Older").click();
  await tokens.getByText("Older").click();
  await expect(page).toHaveURL("/account?forkBefore=20&before=5");
  await forks.getByText("Newest").click();
  await expect(page).toHaveURL("/account?before=5");
  await expect(page.getByText(/repo fork 8 retry-work/)).toContainText(
    d.pending_forks.items[0]!.request_id,
  );
  await tokens.getByText("Newest").click();
  await expect(page).toHaveURL("/account");
});

test("overflow directs cancellation, Account retries original UUID and cancels hidden sources with a new UUID", async ({
  page,
}) => {
  const attempts: Record<string, string>[] = [];
  const cancellations: Record<string, string>[] = [];
  let hidden = false,
    cancelled = false;
  const target = d.pending_forks.items[0]!;
  await open(page, root, {
    ...source,
    ...account,
    "/account/package-tokens": send({ items: [], next: null }),
    "/account/dispatch-tokens": send({ items: [], next: null }),
    "/account/forks": (r) =>
      r.fulfill({
        json: {
          items: cancelled ? [] : [{ ...target, source: hidden ? null : target.source }],
          next: null,
        },
      }),
    [root + "/forks"]: (r) => {
      attempts.push(r.request().postDataJSON());
      if (attempts.length === 1) return r.fulfill({ status: 413, json: d.fork_too_large });
      hidden = true;
      return failure(r, 404, "repository_not_found");
    },
    "/account/forks/21/cancel": (r) => {
      cancellations.push(r.request().postDataJSON());
      if (cancellations.length === 1) return r.abort();
      cancelled = true;
      return r.fulfill({ json: d.cancelled_fork });
    },
  });
  await page.getByRole("button", { name: "Fork", exact: true }).click();
  await page.getByLabel("Fork name").fill(target.name);
  await page.getByText("Create private fork").click();
  await expect(page.getByText(/Cancel the pending fork to release/).first()).toBeVisible();
  await expect(page.getByRole("button", { name: /Retry fork|Create private fork/ })).toHaveCount(0);
  await page.getByText("Pending forks on Account").click();
  await page.reload();
  await page.getByRole("button", { name: "Retry fork" }).click();
  await expect(page.getByText(/Source unavailable/)).toBeVisible();
  expect(attempts).toHaveLength(2);
  expect(attempts[1]).toEqual({ name: target.name, request_id: target.request_id });
  await expect(page.getByText(/lab\/example|repo fork 8/)).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Retry fork" })).toHaveCount(0);
  await page.getByText("Cancel fork", { exact: true }).click();
  const input = page.getByLabel(/Type retry-work/);
  await input.fill("wrong");
  await expect(page.getByText("Confirm cancellation")).toBeDisabled();
  await input.fill(target.name);
  await page.getByText("Confirm cancellation").click();
  await expect(page.getByText("Retry cancellation")).toBeVisible();
  await page.getByRole("button", { name: "Package tokens" }).click();
  await expect(page.getByRole("heading", { name: "New package token" })).toBeVisible();
  await expect(page.getByText("Retry cancellation")).toBeVisible();
  await page.getByRole("button", { name: "Dispatch tokens" }).click();
  await expect(page.getByRole("heading", { name: "New dispatch token" })).toBeVisible();
  await page.getByText("Retry cancellation").click();
  await expect(page.getByText(/Cancellation confirmed/)).toBeVisible();
  expect(cancellations[1]).toEqual(cancellations[0]);
  expect(cancellations[0]?.request_id).not.toBe(target.request_id);
});

test("Back from a profile tab discards the old biography, counts and private links after revocation", async ({
  page,
}) => {
  let revoked = false;
  await open(page, "/people/alex?tab=repos", {
    "/people/alex": (r) =>
      revoked ? failure(r, 404, "not_found") : r.fulfill({ json: d.profile }),
    "/people/alex/repos": send(d.profile_repos),
    "/people/alex/activity": send(d.activity),
  });
  await expect(page.getByText(d.profile.bio)).toBeVisible();
  await expect(page.getByRole("link", { name: /example.*owner/ })).toBeVisible();
  await page.getByText("Activity (2)").click();
  await expect(page.getByText(/Honor Retry/)).toBeVisible();
  revoked = true;
  await page.goBack();
  await expect(page.getByRole("alert")).toContainText("not_found");
  await expect(page.getByText(d.profile.bio)).toHaveCount(0);
  await expect(page.getByText(/Repositories \(1\)|Activity \(2\)|Honor Retry|example/)).toHaveCount(
    0,
  );
});

test("an interrupted fork is recoverable from Account without the original browser draft", async ({
  page,
}) => {
  const item = d.pending_forks.items[0]!;
  await page.setViewportSize({ width: 320, height: 760 });
  await open(page, "/account", {
    ...account,
    ...copy,
    [root + "/forks"]: (r) => {
      expect(r.request().postDataJSON()).toEqual({ name: item.name, request_id: item.request_id });
      return r.fulfill({ json: d.fork_created });
    },
  });
  await expect(page.getByText(/repo fork 8 retry-work/)).toBeVisible();
  await fits(page);
  const trigger = page.getByRole("button", { name: "Cancel fork" }).first();
  await trigger.press("Enter");
  await page.getByLabel(/Type retry-work/).press("Escape");
  await expect(trigger).toBeFocused();
  await page.getByRole("button", { name: "Retry fork" }).click();
  await expect(page).toHaveURL(fork);
  await expect(page.getByLabel("Copy upstream command")).toBeVisible();
  await expect(page.getByLabel("Copy clone command")).toBeVisible();
  await fits(page);
});

test("private intervals hide pending access, recover an authorized draft and remove fork controls on denial", async ({
  page,
}) => {
  let failed = false;
  let published = true;
  await open(page, root, {
    ...source,
    [root]: (r) =>
      failed
        ? failure(r, 503, "service_unavailable")
        : r.fulfill({
            json: published ? identity.member_explore.items[0] : { ...identity.read_token, id: 8 },
          }),
    [root + "/social"]: (r) => r.fulfill({ json: published ? d.social : d.hidden_source }),
    [root + "/forks"]: (r) => {
      published = false;
      return failure(r, 403, "forbidden");
    },
  });
  await page.getByRole("button", { name: "Fork", exact: true }).click();
  const field = page.getByLabel("Fork name");
  await field.fill("draft-name");
  failed = true;
  await page.getByLabel("Refresh access").click();
  await expect(page.getByRole("alert")).toContainText("refresh permissions");
  await expect(field).toHaveCount(0);
  failed = false;
  await page.getByRole("button", { name: "Retry", exact: true }).click();
  await expect(field).toHaveValue("draft-name");
  await page.getByText("Create private fork").click();
  await expect(page.getByText("pending forks on Account")).toBeVisible();
  await expect(field).toHaveCount(0);
  await expect(page.getByText(/draft-name/)).toHaveCount(0);
});
