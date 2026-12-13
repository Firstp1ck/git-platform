import { expect, test, type Route } from "@playwright/test";
import s from "../../wiki/fixtures/runs.json" with { type: "json" };
import distribution from "../../wiki/fixtures/distribution.json" with { type: "json" };
import { open, repo, capture, failure, fits } from "./fixtures";

const list = repo + "/automation/runs/51";
const path = list + "/artifacts";
const file = path + "/52";
const mock = (json: unknown) => (route: Route) => route.fulfill({ json });
const commands = s.workflow.expanded.map((step) => ({
  ...step,
  artifact: { filename: "build.bin" },
}));
const workflow = {
  ...s.workflow,
  expanded: commands,
  definition: { ...s.workflow.definition, steps: commands },
};
const item = {
  ...distribution.asset,
  audience: "members",
  step: "unit",
  expires_at: new Date(Date.now() + 30 * 86400000).toISOString(),
};
const handlers = {
  [repo + "/automation/workflows"]: mock({ items: [workflow] }),
  [repo + "/automation/workflows/8"]: mock(workflow),
  [list]: mock(s.run),
  [list + "/log"]: mock(s.unpublished_log),
  [path]: mock({ items: [item] }),
  [file]: mock(item),
  [file + "/content"]: (r: Route) =>
    r.fulfill({
      body: "abc",
      headers: {
        "Content-Type": "application/octet-stream",
        "Content-Length": "3",
        "X-Content-SHA256": item.sha256,
      },
    }),
};

test("members verify a private artifact before downloading and confirm a matching release", async ({
  page,
}) => {
  const calls: Record<string, string>[] = [];
  const release = {
    id: 8,
    title: "Release candidate",
    author: "lab",
    created_at: item.created_at,
    source: { kind: "tag", name: "v1", commit: s.run.oid, oid: s.run.oid },
  };
  await open(page, repo + "/runs/51", {
    ...handlers,
    [repo + "/releases"]: mock({
      items: [
        release,
        {
          ...release,
          id: 9,
          title: "Unrelated",
          source: { ...release.source, commit: "f".repeat(40) },
        },
      ],
      next: null,
    }),
    [file + "/promote"]: (r) => {
      calls.push(r.request().postDataJSON());
      return r.fulfill({ json: { id: 1 } });
    },
  });
  const card = page.getByRole("region", { name: "Private workflow artifacts" });
  await expect(card.getByText("Repository members")).toBeVisible();
  await capture(page, "artifacts-desktop");
  await card.getByRole("button", { name: "Verify download" }).click();
  const download = card.getByRole("link", { name: "Download build.bin" });
  await expect(download).toBeFocused();
  const saved = page.waitForEvent("download");
  await download.click();
  expect((await saved).suggestedFilename()).toBe("build.bin");
  await card.getByRole("button", { name: "Dismiss" }).click();
  await card.getByRole("button", { name: "Add to release" }).click();
  const select = card.getByRole("combobox");
  await expect(select.locator("option")).toHaveCount(2);
  await select.selectOption("8");
  const submit = card.getByRole("button", { name: "Publish release asset" });
  await expect(submit).toBeDisabled();
  await page.setViewportSize({ width: 320, height: 780 });
  await capture(page, "artifacts-phone");
  await card.getByLabel("Confirm private publication").check();
  await submit.click();
  await expect(card.getByRole("link", { name: "release #8" })).toBeVisible();
  expect(calls).toEqual([
    { release_id: "8", sha256: item.sha256, visibility: "private", request_id: expect.any(String) },
  ]);
});

test("space output cannot be promoted and an expired transfer creates no link", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 780 });
  await open(page, repo + "/runs/51", {
    ...handlers,
    [path]: mock({ items: [{ ...item, audience: "space" }] }),
    [file]: (r) => failure(r, 410, "artifact_expired"),
  });
  await expect(page.getByText("Private space", { exact: false }).first()).toBeVisible();
  await expect(page.getByRole("button", { name: "Add to release" })).toHaveCount(0);
  await page.getByRole("button", { name: "Verify download" }).click();
  await expect(page.getByText(/This artifact has expired/)).toBeVisible();
  await expect(page.getByRole("link", { name: "Download build.bin" })).toHaveCount(0);
  await fits(page);
});

test("a verified link and release action disappear at expiry", async ({ page }) => {
  const now = Date.now();
  await page.clock.install({ time: new Date(now) });
  await open(page, repo + "/runs/51", {
    ...handlers,
    [path]: mock({ items: [{ ...item, expires_at: new Date(now + 60000).toISOString() }] }),
  });
  await page.getByRole("button", { name: "Verify download" }).click();
  const link = page.getByRole("link", { name: "Download build.bin" });
  await expect(link).toBeVisible();
  await page.clock.fastForward(61000);
  await expect(page.getByText(/This artifact has expired/)).toBeVisible();
  await expect(link).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Add to release" })).toHaveCount(0);
});
