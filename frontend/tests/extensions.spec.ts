import { expect, test, type Page, type Route } from "@playwright/test";
import manifest from "../../wiki/fixtures/extensions.json" with { type: "json" };
import s from "../../wiki/fixtures/integrations.json" with { type: "json" };
import { open, repo, fits, failure } from "./fixtures";

const settings = repo + "/settings?tab=integrations";
const api = repo + "/integrations";
const hooks = api + "/hooks";
const services = api + "/extensions";
const mock = (json: unknown) => (r: Route) => r.fulfill({ json });
const button = (page: Page, name: string) => page.getByRole("button", { name, exact: true });
const base = {
  [api + "/contribution-policy"]: mock(s.policy),
  [api + "/deliveries"]: mock(s.deliveries),
};
const target = s.hooks.destinations[0]!;
const empty = { ...s.hooks, items: [] };
const service = { name: target.name, revision: target.revision, manifest };
const catalog = { configuration: "ready", destinations: [service], subscriptions: [] };
const consent = "Confirm private event sharing";

for (const first of [hooks, services]) {
  test("subscription waits for both reads when " + first + " arrives first", async ({ page }) => {
    let resume!: () => void;
    const gate = new Promise<void>((resolve) => (resume = resolve));
    const read = (path: string, json: unknown) => async (r: Route) => {
      if (path !== first) await gate;
      await r.fulfill({ json });
    };
    const received = page.waitForResponse((r) => r.url().endsWith(first));
    await open(page, settings, {
      ...base,
      [hooks]: read(hooks, empty),
      [services]: read(services, catalog),
    });
    await received;
    await expect(page.getByLabel("Destination")).toHaveCount(0);
    resume();
    await page.getByLabel("Destination").selectOption("builds");
    await expect(page.getByLabel("issue.opened")).toHaveCount(0);
    await expect(page.getByText(manifest.description)).toBeVisible();
    const help = page.getByRole("link", {
      name: /Help at https:\/\/builds.example.org\/help\/releases/,
    });
    await expect(help).toHaveAttribute("target", "_blank");
    await expect(help).toHaveAttribute("rel", "noopener noreferrer");
    await expect(help).toHaveAttribute("href", target.origin + manifest.helpPath);
    await page.getByLabel("release.published").press("Space");
    await expect(page.getByText("subject_id", { exact: true })).toBeVisible();
    await page.getByLabel(consent).check();
    await button(page, "Clear selection").press("Enter");
    await expect(page.getByText(manifest.title)).toHaveCount(0);
    await expect(button(page, "Subscribe")).toBeDisabled();
  });
}

test("rotation clears consent and prunes events, while uncertain replay retains the approved revision", async ({
  page,
}) => {
  const changes: Record<string, string>[] = [];
  let revision = target.revision;
  let expanded = true;
  let release!: () => void;
  const gate = new Promise<void>((resolve) => (release = resolve));
  await open(page, settings, {
    ...base,
    [hooks]: async (r) => {
      if (r.request().method() === "GET")
        return r.fulfill({ json: { ...empty, destinations: [{ ...target, revision }] } });
      changes.push(r.request().postDataJSON());
      if (changes.length === 1) {
        expanded = false;
        revision = "b".repeat(64);
        return failure(r, 409, "destination_changed");
      }
      if (changes.length === 2) {
        await gate;
        revision = "c".repeat(64);
        return r.abort();
      }
      return r.fulfill({ json: s.subscribed });
    },
    [services]: (r) =>
      r.fulfill({
        json: {
          ...catalog,
          destinations: [
            {
              ...service,
              revision,
              manifest: expanded
                ? { ...manifest, allowedEvents: ["issue.opened", "release.published"] }
                : manifest,
            },
          ],
        },
      }),
  });
  await page.getByLabel("Destination").selectOption("builds");
  await page.getByLabel("issue.opened").check();
  await page.getByLabel("release.published").check();
  await page.getByLabel(consent).check();
  await button(page, "Subscribe").click();
  await expect(page.getByText(/Rejected destination_changed/)).toBeVisible();
  await expect(page.getByLabel(consent)).toBeVisible();
  await expect(page.getByLabel(consent)).not.toBeChecked();
  await expect(page.getByLabel("issue.opened")).toHaveCount(0);
  await expect(button(page, "Subscribe")).toBeDisabled();
  await page.getByLabel(consent).press("Space");
  await button(page, "Subscribe").press("Enter");
  await expect(button(page, "Subscribing…")).toBeDisabled();
  release();
  await expect(page.getByText(/result is uncertain/)).toBeVisible();
  await button(page, "Retry subscription").click();
  await expect(page.getByText(/acknowledged/)).toBeVisible();
  expect(changes[0]!.events).toBe("issue.opened,release.published");
  expect(changes[1]!.events).toBe("release.published");
  expect(changes[1]!.revision).toBe("b".repeat(64));
  expect(changes[1]!.request_id).not.toBe(changes[0]!.request_id);
  expect(changes[2]).toEqual(changes[1]);
});

test("stale, failed and empty catalogs retain inspection and removal without relabeling an old installation", async ({
  page,
}) => {
  let removed = false;
  let attempt = 0;
  const plain = { ...target, name: "plain" };
  await open(page, settings, {
    ...base,
    [hooks]: (r) =>
      r.fulfill({
        json: {
          ...s.hooks,
          destinations: [target, plain],
          items: removed ? [] : [{ ...s.hooks.items[0], active: false }],
        },
      }),
    [services]: (r) => {
      attempt++;
      if (attempt === 3 || attempt === 4) return failure(r, 404, "repository_unavailable");
      return r.fulfill({
        json: {
          ...catalog,
          destinations: [
            {
              ...service,
              revision: attempt === 1 ? "b".repeat(64) : target.revision,
              manifest: removed ? null : manifest,
            },
            { name: plain.name, revision: plain.revision, manifest: null },
          ],
          subscriptions: removed ? [] : [{ name: "builds", id: 3, revision: "b".repeat(64) }],
        },
      });
    },
    [hooks + "/3/remove"]: (r) => {
      removed = true;
      return r.fulfill({ json: s.ack });
    },
  });
  await expect(page.getByText(/destinations changed/)).toBeVisible();
  await expect(page.getByLabel("Destination")).toHaveCount(0);
  await button(page, "Retry catalog").click();
  await expect(page.getByLabel("Destination")).toBeVisible();
  await expect(page.getByText(manifest.description)).toHaveCount(0);
  await button(page, "Refresh integrations").click();
  await expect(page.getByText(/catalog is unavailable/)).toBeVisible();
  await expect(page.getByLabel("Destination")).toHaveCount(0);
  await expect(page.getByRole("link", { name: /Delivery #26/ })).toBeVisible();
  await button(page, "Remove builds").click();
  await button(page, "Confirm removal").click();
  await expect(page.getByRole("heading", { name: "Event subscriptions" })).toBeFocused();
  await button(page, "Retry catalog").click();
  await expect(page.getByText("No extensions configured.")).toBeVisible();
  await page.getByLabel("Destination").selectOption("plain");
  await expect(page.getByLabel("issue.opened")).toBeVisible();
});

test("removal restores focus even if the next subscriptions read fails", async ({ page }) => {
  let removed = false;
  await open(page, settings, {
    ...base,
    [hooks]: (r) => (removed ? failure(r, 503, "unavailable") : mock(s.hooks)(r)),
    [services]: mock(catalog),
    [hooks + "/3/remove"]: (r) => {
      removed = true;
      return r.fulfill({ json: s.ack });
    },
  });
  await button(page, "Remove builds").click();
  await button(page, "Confirm removal").click();
  await expect(button(page, "Retry")).toBeVisible();
  await expect(page.getByRole("heading", { name: "Event subscriptions" })).toBeFocused();
});

test("a denied catalog read removes owner details, even during an edit", async ({ page }) => {
  let denied = false;
  await page.setViewportSize({ width: 320, height: 780 });
  await page.emulateMedia({ reducedMotion: "reduce" });
  await open(page, settings, {
    ...base,
    [hooks]: mock(empty),
    [services]: (r) =>
      denied
        ? failure(r, 403, "forbidden")
        : r.fulfill({
            json: {
              ...catalog,
              destinations: [
                { ...service, manifest: { ...manifest, description: "X".repeat(500) } },
              ],
            },
          }),
  });
  await page.getByLabel("Destination").selectOption("builds");
  await expect(page.getByText(manifest.title)).toBeVisible();
  await fits(page);
  denied = true;
  await button(page, "Refresh integrations").click();
  await expect(page.getByText(/Access to integrations was denied/)).toBeVisible();
  await expect(page.getByText(manifest.title)).toHaveCount(0);
  await expect(page.getByLabel("Destination")).toHaveCount(0);
});
