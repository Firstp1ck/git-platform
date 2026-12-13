import { expect, test, type Page, type Route } from "@playwright/test";
import sample from "../../docs/fixtures/mirrors.json" with { type: "json" };
import f from "../../docs/fixtures/responses.json" with { type: "json" };
import identity from "../../docs/fixtures/identity.json" with { type: "json" };
import discovery from "../../docs/fixtures/discovery.json" with { type: "json" };
import { capture, failure, fits, open, repo } from "./fixtures";

const settings = repo + "/settings?tab=mirrors";
const path = repo + "/mirrors";
const list = sample.list;
const mirror = list.items[0]!;
const remote = list.remotes[0]!;
const owner = { ...f.repo, owner: "alice" };
const mock = (json: unknown) => (r: Route) => r.fulfill({ json });
const admin = {
  "/people/alice": mock({ ...discovery.self_profile, user: "alice" }),
  [repo + "/access"]: mock(identity.access),
  [repo + "/audit"]: mock(identity.audit),
  [repo]: mock(owner),
  "/session": mock({ ...f.session, user: "alice" }),
};
const button = (page: Page, name: string) => page.getByRole("button", { name, exact: true });
const uuid = expect.stringMatching(/^[0-9a-f-]{36}$/);

test("queued mirrors can be paused at 320px and stay paused after reload", async ({ page }) => {
  let state = "preview_queued";
  await open(page, repo + "/settings", {
    ...admin,
    [path]: (r) =>
      r.fulfill({
        json: {
          ...list,
          items: [
            {
              ...mirror,
              state,
              checked_at: null,
              digest: null,
              result: "none",
              changes: [],
              total: 0,
            },
          ],
        },
      }),
    [path + "/7/pause"]: (r) => {
      expect(r.request().postDataJSON()).toEqual({ request_id: uuid, version: "3" });
      state = "paused";
      return r.fulfill({ json: sample.ok });
    },
  });
  await page.getByRole("link", { name: "Mirrors", exact: true }).click();
  await expect(page).toHaveURL(settings);
  await expect(page.getByRole("link", { name: "Mirrors", exact: true })).toHaveAttribute(
    "aria-current",
    "page",
  );
  await expect(page.getByText(remote.url, { exact: true })).toBeVisible();
  await expect(page.getByText(/queued/i).first()).toBeVisible();
  await page.setViewportSize({ width: 320, height: 900 });
  await capture(page, "mirrors-phone");
  await button(page, "Pause").click();
  await expect(page.getByText(/paused/i).first()).toBeVisible();
  await page.reload();
  await expect(page.getByText(/paused/i).first()).toBeVisible();
  await fits(page);
});

const empty = { ...list, items: [] };
const paused = { ...mirror, state: "paused", version: 6, digest: null, result: "remote_error" };
const ownerUrl = sample.custom.url;
const reserved = "https://git.example.org/prefix/git/spaces/1/" + "a".repeat(32) + ".git";
const permission = (page: Page) => page.getByLabel(/Allow a read-only preview/);
const auth = (page: Page) => page.getByLabel(/Use a dedicated username/);
const token = (page: Page) => page.getByLabel("Access token", { exact: true });
const urlField = (page: Page) => page.getByLabel("HTTPS repository URL");

test("operator Exact setup pins the authority and discards stale consent without losing filters", async ({
  page,
}) => {
  const writes: Record<string, string>[] = [];
  let revision = remote.revision;
  await open(page, settings, {
    ...admin,
    [path]: (r) => {
      if (r.request().method() === "GET")
        return r.fulfill({
          json: {
            ...empty,
            remotes: [{ ...remote, revision }],
            mode_version: writes.length ? 2 : 1,
          },
        });
      writes.push(r.request().postDataJSON());
      if (writes.length === 1) {
        revision = sample.reconnect.revision;
        return failure(r, 409, "destination_changed");
      }
      return r.fulfill({ json: sample.created });
    },
  });
  await page.emulateMedia({ reducedMotion: "reduce" });
  await button(page, "Add mirror").press("Enter");
  await expect(page.getByLabel("Direction")).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(page.getByRole("combobox", { name: "Connection", exact: true })).toBeFocused();
  await page.keyboard.press("ArrowDown");
  await page.getByLabel("Conflict policy").selectOption("exact");
  await page.getByLabel("Schedule").selectOption("3600");
  await page.getByLabel("Sync on push").press("Space");
  await page.getByRole("combobox", { name: "Branches", exact: true }).selectOption("selected");
  const branches = page.getByLabel("Branch names");
  await branches.fill("main,release");
  await expect(auth(page)).toHaveCount(0);
  await permission(page).press("Space");
  const submit = button(page, "Queue preview");
  await expect(submit).toBeDisabled();
  const emptyTarget = page.getByLabel(/I created a new/);
  await emptyTarget.press("Space");
  await expect(page.getByText(/shares private history/)).toBeVisible();
  await capture(page, "mirrors-setup");
  await page.setViewportSize({ width: 320, height: 780 });
  await fits(page);
  await submit.press("Enter");
  await expect(page.getByText(/connection changed/i)).toBeVisible();
  await expect(page.getByText(revision, { exact: true })).toBeVisible();
  await expect(branches).toHaveValue("main,release");
  await expect(permission(page)).not.toBeChecked();
  await expect(emptyTarget).not.toBeChecked();
  await permission(page).check();
  await emptyTarget.check();
  await submit.click();
  await expect(page.getByText(/Preview requested/)).toBeVisible();
  expect(writes[0]).toEqual({ ...sample.create, request_id: uuid });
  expect(writes[1]).toEqual({ ...sample.create, request_id: uuid, revision, mode_version: "2" });
  expect(writes[0]!.request_id).not.toBe(writes[1]!.request_id);
});

test("owner pull validates the endpoint before credentials and clears sensitive fields after an uncertain response", async ({
  page,
}) => {
  const writes: unknown[] = [];
  const example = "example-only-credential";
  await open(page, settings, {
    ...admin,
    [path]: (r) => {
      if (r.request().method() === "GET")
        return r.fulfill({ json: { ...empty, configuration: "invalid", remotes: [] } });
      writes.push(r.request().postDataJSON());
      return r.fulfill({ status: 502, json: { code: example, detail: example } });
    },
  });
  await button(page, "Add mirror").click();
  await page.getByLabel("Direction").selectOption("pull");
  await page.getByRole("combobox", { name: "Connection", exact: true }).selectOption("owner");
  await page.getByLabel("Conflict policy").selectOption("exact");
  await expect(page.getByRole("link", { name: "create a new repository" })).toHaveAttribute(
    "href",
    "/new",
  );
  await page.getByLabel("Conflict policy").selectOption("preserve");
  await expect(page.getByLabel("Sync on push")).toHaveCount(0);
  await page.getByLabel("Include all tags").check();
  await urlField(page).fill(reserved);
  await expect(auth(page)).toHaveCount(0);
  await expect(button(page, "Queue preview")).toHaveCount(0);
  await urlField(page).fill("https://me:example@git.example.org/a");
  await expect(urlField(page)).toHaveValue("");
  await urlField(page).fill(ownerUrl);
  await auth(page).check();
  const user = page.getByLabel("Remote username");
  await user.fill("sample");
  await token(page).fill(example);
  await user.fill("second");
  await expect(token(page)).toHaveValue("");
  await token(page).fill(example);
  await urlField(page).fill(ownerUrl + "2");
  await expect(token(page)).toHaveCount(0);
  await urlField(page).fill(ownerUrl);
  await auth(page).check();
  await expect(token(page)).toHaveValue("");
  await expect(token(page)).toHaveAttribute("type", "password");
  await page.setViewportSize({ width: 320, height: 780 });
  await fits(page);
  await user.fill("sample");
  await token(page).fill(example);
  await permission(page).check();
  await button(page, "Queue preview").click();
  await expect(page.getByText(/result is uncertain/)).toBeVisible();
  await expect(page.getByText(example)).toHaveCount(0);
  await expect(token(page)).toHaveCount(0);
  await expect(button(page, "Queue preview")).toBeDisabled();
  expect(page.url()).not.toContain(example);
  expect(
    await page.evaluate(() =>
      JSON.stringify([localStorage, sessionStorage, document.body.innerHTML]),
    ),
  ).not.toContain(example);
  expect(writes).toEqual([
    { ...sample.custom, username: "sample", token: example, request_id: uuid },
  ]);
  await button(page, "Refresh mirrors").click();
  await expect(urlField(page)).toHaveValue(ownerUrl);
  await expect(permission(page)).not.toBeChecked();
  await expect(page.getByLabel("Include all tags")).toBeChecked();
  expect(writes).toHaveLength(1);
});

test("separate Exact approval covers the reviewed digest and refresh discards both consents", async ({
  page,
}) => {
  const writes: unknown[] = [];
  let item = mirror;
  await open(page, settings, {
    ...admin,
    [path]: (r) => r.fulfill({ json: { ...list, items: [item] } }),
    [path + "/7/approve"]: (r) => {
      writes.push(r.request().postDataJSON());
      item = { ...mirror, version: 4, digest: "c".repeat(64) };
      return r.fulfill({ status: 409, json: sample.conflict });
    },
  });
  const consent = page.getByLabel(/I approve transferring/);
  const exact = page.getByLabel(/I allow Exact/);
  const approve = button(page, "Approve and sync");
  await expect(page.getByText("main, release", { exact: true })).toBeVisible();
  await expect(page.getByText(/remote protects its current default/)).toBeVisible();
  await consent.check();
  await expect(approve).toBeDisabled();
  await exact.check();
  await capture(page, "mirrors-review");
  await approve.click();
  await expect(page.getByText(/repository changed/)).toBeVisible();
  await expect(consent).not.toBeChecked();
  await expect(exact).not.toBeChecked();
  expect(writes).toEqual([{ ...sample.approve, request_id: uuid }]);
  await consent.check();
  await exact.check();
  await button(page, "Refresh mirrors").click();
  await expect(approve).toBeDisabled();
  await page.evaluate(() => {
    document.body.style.zoom = "200%";
  });
  await capture(page, "mirrors-zoom");
});

test("operator reconnect follows the reviewed revision only at the original URL", async ({
  page,
}) => {
  let current = { ...remote, revision: sample.reconnect.revision };
  const writes: unknown[] = [];
  await open(page, settings, {
    ...admin,
    [path]: (r) =>
      r.fulfill({
        json: { ...list, remotes: [current], items: [{ ...paused, available: false }] },
      }),
    [path + "/7/reconnect"]: (r) => {
      writes.push(r.request().postDataJSON());
      current = { ...current, url: ownerUrl };
      return failure(r, 409, "destination_changed");
    },
  });
  await button(page, "Reconnect").click();
  await expect(page.getByText(current.revision, { exact: true })).toBeVisible();
  await expect(auth(page)).toHaveCount(0);
  await permission(page).check();
  await button(page, "Reconnect and preview").click();
  await expect(page.getByText(/connection changed/i)).toBeVisible();
  await expect(button(page, "Reconnect")).toHaveCount(0);
  expect(writes).toEqual([{ ...sample.reconnect, request_id: uuid }]);
  await button(page, "Remove").click();
  await expect(button(page, "Cancel")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(button(page, "Remove")).toBeFocused();
});

test("an older host leaves Integrations accessible and keeps the missing route local", async ({
  page,
}) => {
  await open(page, settings, {
    ...admin,
    [path]: (r) => failure(r, 404, "not_found"),
    [repo + "/integrations/hooks"]: (r) => failure(r, 404, "not_found"),
    [repo + "/integrations/contribution-policy"]: (r) => failure(r, 404, "not_found"),
    [repo + "/integrations/deliveries"]: (r) => failure(r, 404, "not_found"),
  });
  await expect(page.getByText(/mirrors are unavailable/i)).toBeVisible();
  await page.getByRole("link", { name: "Integrations", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Integrations", exact: true })).toBeVisible();
});

test("a non-owner cannot open Mirrors and a rejected write clears private results", async ({
  page,
}) => {
  let denied = false;
  await open(page, settings, {
    ...admin,
    [repo]: (r) =>
      r.fulfill({ json: denied ? { ...owner, role: "writer", can_administer: false } : owner }),
    [path]: mock(list),
    [path + "/7/pause"]: (r) => failure(r, 403, "forbidden"),
  });
  await expect(page.getByText(remote.url, { exact: true })).toBeVisible();
  await button(page, "Pause").click();
  await expect(page.getByText(/Only the repository owner can manage mirrors/)).toBeVisible();
  await expect(page.getByText(remote.url)).toHaveCount(0);
  await expect(page.getByText(/refs\/heads/)).toHaveCount(0);
  denied = true;
  await page.reload();
  await expect(page.getByText(/Only the owner can manage/)).toBeVisible();
  await expect(page.getByRole("link", { name: "Mirrors" })).toHaveCount(0);
});

test("an invalid saved private route never offers reconnect credentials", async ({ page }) => {
  await open(page, settings, {
    ...admin,
    [path]: mock({ ...list, items: [{ ...paused, url: reserved, remote: "" }] }),
  });
  await expect(page.getByText(/unexpected response/)).toBeVisible();
  await expect(button(page, "Reconnect")).toHaveCount(0);
  await expect(page.getByText(reserved)).toHaveCount(0);
  await expect(token(page)).toHaveCount(0);
});

test("owner reconnect and a fresh public pull review require separate confirmations", async ({
  page,
}) => {
  const writes: unknown[] = [];
  const link = {
    ...mirror,
    remote: "",
    direction: "pull",
    on_push: false,
    url: ownerUrl,
    branches: [],
    tags: true,
  };
  let item = {
    ...link,
    version: 6,
    state: "paused",
    digest: null as string | null,
    result: "uncertain",
  };
  await open(page, settings, {
    ...admin,
    [repo]: mock({ ...owner, visibility: "public" }),
    [path]: (r) => r.fulfill({ json: { ...list, mode: "public", items: [item] } }),
    [path + "/7/reconnect"]: (r) => {
      writes.push(r.request().postDataJSON());
      item = { ...link, version: 7 };
      return r.fulfill({ json: sample.ok });
    },
    [path + "/7/approve"]: (r) => {
      writes.push(r.request().postDataJSON());
      item = { ...item, state: "sync_queued", version: 8, digest: null };
      return r.fulfill({ json: sample.ok });
    },
  });
  await expect(page.getByText(/destination may have changed/)).toBeVisible();
  await expect(button(page, "Add mirror")).toHaveCount(0);
  await button(page, "Reconnect").click();
  await auth(page).check();
  await page.getByLabel("Remote username").fill("sample");
  await token(page).fill("example-only");
  await permission(page).check();
  await button(page, "Reconnect and preview").click();
  await expect(page.getByText(/makes incoming history public/)).toBeVisible();
  await expect(page.getByText(/source account can see every/)).toBeVisible();
  await expect(token(page)).toHaveCount(0);
  await expect(button(page, "Approve and sync")).toBeDisabled();
  await page.getByLabel(/I approve transferring/).check();
  await page.getByLabel(/I allow Exact/).check();
  await button(page, "Approve and sync").click();
  await expect(page.getByText("Sync queued")).toBeVisible();
  expect(writes).toEqual([
    {
      ...sample.reconnect,
      revision: "",
      url: ownerUrl,
      username: "sample",
      token: "example-only",
      request_id: uuid,
    },
    { ...sample.approve, version: "7", request_id: uuid },
  ]);
});

test("Hybrid excludes pulls and only offers controls for idle or queued links", async ({
  page,
}) => {
  const writes: unknown[] = [];
  let current = { ...mirror, policy: "preserve", branches: [] as string[] };
  let removed = false;
  const action = (state: string) => (r: Route) => {
    writes.push(r.request().postDataJSON());
    current = { ...current, state, version: current.version + 1 };
    if (state === "removed") removed = true;
    return r.fulfill({ json: sample.ok });
  };
  await open(page, settings, {
    ...admin,
    [repo]: mock({ ...owner, visibility: "public" }),
    [path]: (r) =>
      r.fulfill({
        json: {
          ...list,
          mode: "hybrid",
          items: removed
            ? []
            : [{ ...current, digest: current.state === "review" ? mirror.digest : null }],
        },
      }),
    [path + "/7/approve"]: action("syncing"),
    [path + "/7/sync"]: action("sync_queued"),
    [path + "/7/pause"]: action("paused"),
    [path + "/7/preview"]: action("checking"),
    [path + "/7/remove"]: action("removed"),
  });
  await button(page, "Add mirror").click();
  await expect(page.getByRole("option", { name: /Pull into/ })).toBeDisabled();
  await button(page, "Cancel").click();
  await expect(button(page, "Add mirror")).toBeFocused();
  await expect(page.getByText(/public store/, { exact: false }).first()).toBeVisible();
  await expect(page.getByText(/published review branches/).first()).toBeVisible();
  await expect(page.getByLabel(/I allow Exact/)).toHaveCount(0);
  await page.getByLabel(/I approve transferring/).check();
  await button(page, "Approve and sync").click();
  await expect(page.getByText("Sync in progress")).toBeVisible();
  await expect(button(page, "Pause")).toHaveCount(0);
  await expect(button(page, "Remove")).toHaveCount(0);
  current = { ...current, state: "active", version: 5, result: "synced" };
  await button(page, "Refresh mirrors").click();
  await button(page, "Sync now").click();
  await expect(page.getByText("Sync queued")).toBeVisible();
  await button(page, "Pause").click();
  await button(page, "Preview again").click();
  await permission(page).check();
  await button(page, "Queue preview").click();
  await expect(page.getByText("Checking both copies")).toBeVisible();
  await expect(button(page, "Remove")).toHaveCount(0);
  current = { ...current, state: "paused", version: 9, result: "conflict" };
  await button(page, "Refresh mirrors").click();
  await expect(page.getByText(/align both copies/)).toBeVisible();
  await button(page, "Remove").click();
  await button(page, "Confirm removal").click();
  await expect(page.getByText("No mirrors yet")).toBeVisible();
  expect(writes).toEqual([
    { ...sample.approve, request_id: uuid, confirm: "sync" },
    ...["5", "6", "7", "9"].map((version) => ({ request_id: uuid, version })),
  ]);
});

test("a pending pause blocks duplicate requests and a busy response refreshes without claiming success", async ({
  page,
}) => {
  let attempts = 0;
  let release!: () => void;
  const pending = new Promise<void>((resolve) => {
    release = resolve;
  });
  await open(page, settings, {
    ...admin,
    [path]: (r) =>
      r.fulfill({
        json: {
          ...list,
          items: [{ ...mirror, state: attempts ? "syncing" : "sync_queued", digest: null }],
        },
      }),
    [path + "/7/pause"]: async (r) => {
      attempts++;
      await pending;
      return failure(r, 409, "mirror_busy");
    },
  });
  try {
    await button(page, "Pause").press("Enter");
    await expect(page.getByText(/Submitting mirror request/)).toBeVisible();
    await expect(button(page, "Pause")).toBeDisabled();
    await page.keyboard.press("Enter");
    await expect(button(page, "Refresh mirrors")).toBeDisabled();
  } finally {
    release();
  }
  await expect(page.getByText(/Let the worker finish/)).toBeVisible();
  await expect(page.getByText("Sync in progress")).toBeVisible();
  await expect(page.getByText(/Request accepted/)).toHaveCount(0);
  expect(attempts).toBe(1);
});
