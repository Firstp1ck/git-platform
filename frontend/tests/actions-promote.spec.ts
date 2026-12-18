import { expect, test, type Page, type Route } from "@playwright/test";
import a from "../../wiki/fixtures/actions.json" with { type: "json" };
import f from "../../wiki/fixtures/responses.json" with { type: "json" };
import { failure, fits, open, repo } from "./fixtures";

const detail = repo + "/actions/runs/51";
const artifacts = detail + "/artifacts";
const path = artifacts + "/8/promote";
const releases = repo + "/releases";
const run = structuredClone(a.run);
run.status = run.latest_attempt.status = run.attempts[0]!.status = "succeeded";
for (const job of run.latest_attempt.jobs) if (job.status === "waiting") job.status = "succeeded";
const artifact = {
  id: 8,
  name: "a".repeat(116) + ".zip",
  size: 520,
  sha256: "a".repeat(64),
  attempt_number: 1,
  job: "build",
  job_status: "succeeded",
  expires_at: "2099-01-01T00:00:00Z",
  expired: false,
  promotable: true,
};
const release = {
  id: 3,
  title: "Build",
  author: "lab",
  created_at: "2026-01-01T00:00:00Z",
  source: { kind: "tag", name: "v1", oid: "b".repeat(40), commit: run.source_commit },
};
const mock = (json: unknown) => (route: Route) => route.fulfill({ json });
const routes = {
  [detail]: mock(run),
  [artifacts]: mock({ items: [artifact] }),
  [releases]: mock({ items: [release], next: null }),
};
const button = (page: Page, name: string) => page.getByRole("button", { name, exact: true });
const publish = (page: Page) => button(page, "Publish release asset");
const retry = (page: Page) => button(page, "Retry original request");
const add = (page: Page) => page.getByRole("link", { name: "Add to release" });
async function review(page: Page) {
  await page.getByRole("radio", { name: /#3/ }).press("Space");
  await expect(publish(page)).toBeDisabled();
  await page.getByRole("checkbox", { name: /Confirm .* publication/ }).press("Space");
}

test("writer chooses a matching tag across pages and publishes only on explicit confirmation", async ({
  page,
}) => {
  const posts: string[] = [];
  const pages: string[] = [];
  await open(page, detail, {
    ...routes,
    [releases]: (route, query) => {
      const cursor = query.get("before") ?? "";
      pages.push(cursor);
      const id = cursor === "7" ? 6 : 7;
      return cursor === "6"
        ? routes[releases]!(route)
        : mock({
            items: [
              {
                ...release,
                id,
                title: "Mismatch",
                source: { ...release.source, commit: "c".repeat(40) },
              },
            ],
            next: id,
          })(route);
    },
    [path]: (route) => {
      posts.push(route.request().postData()!);
      return mock({ id: 45 })(route);
    },
  });
  await button(page, "Artifacts").press("Enter");
  await expect(add(page)).toHaveAttribute("href", path);
  expect(pages).toEqual([]);
  await add(page).press("Enter");
  for (let i = 0; i < 2; i++) {
    await expect(page.getByText("No matching releases on this page.")).toBeVisible();
    await expect(page.locator("main").getByRole("radio")).toHaveCount(0);
    await button(page, "Older releases").press("Enter");
  }
  await review(page);
  expect(pages).toEqual(["", "7", "6"]);
  expect(run.number).not.toBe(run.id);
  await expect(page.locator("main")).not.toContainText("Run #51");
  await page.keyboard.press("Enter");
  for (const value of [
    artifact.name,
    artifact.sha256,
    "520 bytes",
    run.source_commit,
    "Run ID 51",
    "Artifact #8",
    "Release #3",
    "Tag v1",
    "Only members",
    "withdrawal",
  ])
    await expect(page.locator("main")).toContainText(value);
  await page.setViewportSize({ width: 320, height: 780 });
  for (const colorScheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme });
    await fits(page);
  }
  expect(posts).toEqual([]);
  await publish(page).press("Enter");
  await expect(page.getByText(/recorded asset #45/)).toBeVisible();
  await expect(page.getByRole("link", { name: "release #3" })).toHaveAttribute(
    "href",
    releases + "/3",
  );
  expect(posts).toHaveLength(1);
  expect(JSON.parse(posts[0]!)).toEqual({
    request_id: expect.stringMatching(/^[a-f0-9-]{36}$/),
    release_id: "3",
    filename: artifact.name,
    sha256: artifact.sha256,
    visibility: "private",
  });
});

test("readers keep downloads without release access and guests can return after sign-in", async ({
  page,
}) => {
  let reader = true;
  let reads = 0;
  await open(page, detail, {
    ...routes,
    [repo]: (r) =>
      mock({
        ...f.repo,
        role: reader ? "reader" : "visitor",
        can_push: false,
        can_administer: false,
      })(r),
    [artifacts]: (r) => {
      reads++;
      return routes[artifacts]!(r);
    },
    "/session": (r) => mock(reader ? f.session : f.logout)(r),
  });
  await button(page, "Artifacts").click();
  await expect(button(page, "Verify download")).toBeVisible();
  await expect(add(page)).toHaveCount(0);
  await page.goto(path);
  await expect(page.getByText(/Write access is required/)).toBeVisible();
  reader = false;
  await page.goto(path);
  await expect(page.getByRole("alert").getByRole("link", { name: "Sign in" })).toHaveAttribute(
    "href",
    "/login?next=" + encodeURIComponent(path),
  );
  expect(reads).toBe(1);
});

test("direct load rejects another run, failing run, older server, replacement, expiry and malformed metadata", async ({
  page,
}) => {
  let current = { ...run, id: 52 };
  let listing = routes[artifacts]!;
  await open(page, path, { [detail]: (r) => mock(current)(r), [artifacts]: (r) => listing(r) });
  for (const [data, respond, message] of [
    [{ ...run, id: 52 }, listing, "ineligible"],
    [a.run, listing, "ineligible"],
    [run, (r: Route) => failure(r, 404, "not_found"), "server support"],
    [run, mock({ items: [{ ...artifact, id: 9 }] }), "ineligible"],
    [run, mock({ items: [{ ...artifact, expires_at: "2020-01-01T00:00:00Z" }] }), "ineligible"],
    [run, mock({ items: [{ ...artifact, promotable: false }] }), "ineligible"],
    [run, mock({ items: [{ ...artifact, sha256: "oops" }] }), "Could not load artifacts"],
  ] as const) {
    current = data;
    listing = respond;
    await page.reload();
    await expect(page.locator("main")).toContainText(message);
    await expect(publish(page)).toHaveCount(0);
  }
});

test("a lost reply survives permission checks, purge, CSRF and recovery without automatic writes", async ({
  page,
}) => {
  let visibility = "private";
  let unavailable = false;
  const bodies: string[] = [];
  let reads = 0;
  await open(page, path, {
    ...routes,
    [repo]: (r) =>
      unavailable ? failure(r, 503, "unavailable") : mock({ ...f.repo, visibility })(r),
    [artifacts]: (r) => {
      reads++;
      return mock({ items: reads === 1 ? [artifact] : [] })(r);
    },
    [path]: (r) => {
      bodies.push(r.request().postData()!);
      switch (bodies.length) {
        case 1:
          return r.abort();
        case 2:
          return failure(r, 403, "csrf_failed");
        case 3:
          return failure(r, 503, "recovery_required");
        case 4:
          return mock({ id: 4, extra: true })(r);
        default:
          return mock({ id: 45 })(r);
      }
    },
  });
  await review(page);
  await publish(page).click();
  await expect(retry(page)).toBeVisible();
  await page.getByRole("link", { name: "Back to run ID 51" }).click();
  await button(page, "Stay").click();
  unavailable = true;
  await button(page, "Refresh review").click();
  await expect(page.getByText(/Could not refresh permissions/)).toBeVisible();
  await expect(page.getByText(artifact.name)).toHaveCount(0);
  await expect(retry(page)).toHaveCount(0);
  unavailable = false;
  visibility = "public";
  await button(page, "Retry").click();
  await expect(page.getByText(/repository is now public/)).toBeVisible();
  await expect(page.locator("main")).toContainText(JSON.parse(bodies[0]!).request_id);
  expect(bodies).toHaveLength(1);
  for (let i = 0; i < 4; i++) await retry(page).click();
  await expect(page.getByText(/recorded asset #45/)).toBeVisible();
  expect(bodies).toEqual(Array(5).fill(bodies[0]));
  expect(reads).toBe(1);
});

test("visibility refusal requires a new review, Escape and Cancel send nothing", async ({
  page,
}) => {
  let posts = 0;
  await open(page, path, {
    ...routes,
    [repo]: (r) => mock({ ...f.repo, visibility: posts ? "public" : "private" })(r),
    [path]: (r) => {
      posts++;
      return failure(r, 409, "visibility_changed");
    },
  });
  await review(page);
  await publish(page).click();
  await expect(page.getByText(/Publication refused/)).toBeVisible();
  await expect(retry(page)).toHaveCount(0);
  await review(page);
  await expect(page.getByText(/Anyone can download/)).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page).toHaveURL(detail);
  await page.goto(path);
  await review(page);
  await button(page, "Cancel").click();
  await expect(page).toHaveURL(detail);
  expect(posts).toBe(1);
});

test("missing UUID support disables submission", async ({ page }) => {
  await page.addInitScript(() => Object.defineProperty(crypto, "randomUUID", { value: undefined }));
  await open(page, path, routes);
  await review(page);
  await expect(page.getByText(/generate a request ID/)).toBeVisible();
  await expect(publish(page)).toBeDisabled();
});

for (const loss of ["role", "403", "account", "leave"])
  test("discard unknown outcome on " + loss, async ({ page }) => {
    let writer = true;
    let actor = "lab";
    let posts = 0;
    await open(page, path, {
      ...routes,
      "/session": (r) => mock({ ...f.session, user: actor })(r),
      [repo]: (r) => mock({ ...f.repo, can_push: writer })(r),
      [path]: (r) => (++posts === 1 ? r.abort() : failure(r, 403, "forbidden")),
    });
    await review(page);
    await publish(page).click();
    await expect(retry(page)).toBeVisible();
    if (loss === "role") {
      writer = false;
      await button(page, "Refresh review").click();
      await expect(page.getByText(/Write access is required/)).toBeVisible();
      writer = true;
      await button(page, "Refresh access").click();
    } else if (loss === "403") {
      await retry(page).click();
    } else if (loss === "account") {
      actor = "bob";
      await page.evaluate(() => {
        const channel = new BroadcastChannel("git-platform-session");
        channel.postMessage("changed");
        channel.close();
      });
    } else {
      await page.getByRole("link", { name: "Back to run ID 51" }).click();
      await button(page, "Leave page").click();
      await expect(page).toHaveURL(detail);
      await expect(button(page, "Artifacts")).toBeVisible();
      await page.goBack();
    }
    await expect(page.locator("main").getByRole("radio")).toBeVisible();
    await expect(retry(page)).toHaveCount(0);
    await expect(page.getByRole("checkbox", { name: /Confirm/ })).toHaveCount(0);
    expect(posts).toBe(loss === "403" ? 2 : 1);
  });

test("refresh invalidates consent and expiry closes a reviewed publication", async ({ page }) => {
  const now = Date.parse("2026-12-17T12:00:00Z");
  await page.clock.install({ time: new Date(now) });
  const expiring = { ...artifact, expires_at: new Date(now + 60000).toISOString() };
  await open(page, path, { ...routes, [artifacts]: mock({ items: [expiring] }) });
  await review(page);
  await expect(publish(page)).toBeEnabled();
  await button(page, "Refresh review").click();
  await expect(page.getByRole("radio", { name: /#3/ })).not.toBeChecked();
  await expect(publish(page)).toHaveCount(0);
  await review(page);
  await page.clock.fastForward(61000);
  await expect(page.getByText(/missing, expired or ineligible/)).toBeVisible();
  await expect(publish(page)).toHaveCount(0);
});
