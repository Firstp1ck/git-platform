import { expect, test, type Route } from "@playwright/test";
import sample from "../../docs/fixtures/personal-discovery.json" with { type: "json" };
import fixtures from "../../docs/fixtures/responses.json" with { type: "json" };
import { capture, failure, fits, open } from "./fixtures";
const send = (json: unknown) => (r: Route) => r.fulfill({ json });
const profile = "/people/lab";
const editor = "/account/pins";
const bio = "I collect guides.";
const person = { user: "lab", bio, repositories: 0, contributions: 0 };
const none = { items: [], next: null };
const account = { items: [], version: 0 };

test("picker separates owned projects and other stars, preserves edits, and retries the exact public order", async ({
  page,
}) => {
  const attempts: Record<string, string>[] = [];
  const saved = Promise.withResolvers<void>();
  let authorized = false;
  await open(page, editor, {
    [editor]: async (r) => {
      if (r.request().method() === "GET")
        return r.fulfill({ json: authorized ? sample.editor : account });
      attempts.push(r.request().postDataJSON());
      authorized = true;
      if (attempts.length === 1) {
        await saved.promise;
        return r.abort();
      }
      return r.fulfill({ json: sample.saved });
    },
    "/library": (r, q) => {
      expect(q.get("ownership")).toBe("mine");
      return r.fulfill({ json: sample.library });
    },
    "/library/stars": (r, q) => {
      expect(q.get("ownership")).toBe("others");
      if (q.get("q") === "lost") return failure(r, 503, "service_unavailable");
      return r.fulfill({ json: sample.stars });
    },
  });
  const order = page.getByRole("list", { name: "Pin order" });
  await expect(page.getByRole("button", { name: "Add lab/relay" })).toBeDisabled();
  await expect(page.getByText(/Private repositories can’t/)).toBeVisible();
  await page.getByRole("button", { name: "Add lab/guide" }).click();
  await page.getByRole("button", { name: "Starred", exact: true }).click();
  await page.getByRole("searchbox").fill("lost");
  await expect(page.getByRole("alert")).toContainText("service_unavailable");
  await expect(order).toContainText("lab/guide");
  await page.getByRole("searchbox").fill("example");
  await page.getByRole("button", { name: "Add alex/example" }).click();
  await page.getByRole("button", { name: "Move alex/example up" }).press("Enter");
  await expect(order.getByRole("link").first()).toHaveText("alex/example");
  await expect(order.getByRole("button", { name: "Move alex/example down" })).toBeFocused();
  await page.getByRole("link", { name: "Account", exact: true }).click();
  await page.getByText("Stay", { exact: true }).click();
  await expect(page).toHaveURL(editor);
  const save = page.getByRole("button", { name: "Save pins" });
  await expect(save).toBeDisabled();
  await expect(page.getByText(/current and future biography/)).toBeVisible();
  await page.getByRole("checkbox").check();
  await capture(page, "personal-pins");
  await page.setViewportSize({ width: 375, height: 840 });
  await capture(page, "personal-pins-phone");
  await save.click();
  await expect(page.getByRole("button", { name: "Saving…" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Remove lab/guide" })).toBeDisabled();
  saved.resolve();
  await page.getByText("Retry save").click();
  await expect(page.getByText(/Showing the current order/)).toBeVisible();
  expect(attempts).toEqual([{ ...sample.save_pins, request_id: expect.any(String) }, attempts[0]]);
  await expect(save).toBeDisabled();
  await expect(order.getByRole("link").first()).toHaveText("alex/example");
});

test("all twelve slots remain editable, the thirteenth waits for a removal", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 800 });
  const items = Array.from({ length: 13 }, (_, i) => ({
    ...sample.stars.items[0],
    repo: { ...sample.stars.items[0]!.repo, id: 20 + i, name: "project-" + (i + 1) },
  }));
  await open(page, editor, {
    [editor]: send(account),
    "/library": send(sample.library),
    "/library/stars": send({ ...sample.stars, items, total: 13 }),
  });
  await page.getByRole("button", { name: "Starred", exact: true }).click();
  for (let i = 1; i <= 12; i++)
    await page.getByRole("button", { name: "Add alex/project-" + i, exact: true }).click();
  await expect(page.getByText(/12 of 12 pinned · 0 remaining/)).toBeVisible();
  const extra = page.getByRole("button", { name: "Add alex/project-13" });
  await expect(extra).toBeDisabled();
  await page.getByRole("button", { name: "Remove alex/project-7" }).press("Enter");
  await extra.click();
  await expect(page.getByRole("listitem")).toHaveCount(12);
  await fits(page);
});

for (const problem of ["pins_changed", "pin_unavailable"] as const) {
  test(problem + " compares with a fresh list and hides unavailable projects", async ({ page }) => {
    let writes = 0;
    await open(page, editor, {
      [editor]: (r) => {
        if (r.request().method() === "GET")
          return r.fulfill({ json: writes ? { items: [], version: 2 } : sample.editor });
        writes++;
        return r.fulfill({ status: 409, json: sample[problem] });
      },
      "/library": send(sample.library),
      "/repos/8": (r) => failure(r, 404, "repository_not_found"),
      "/repos/10": send(sample.editor.items[1]),
    });
    await page.getByRole("button", { name: "Move lab/guide up" }).click();
    await page.getByText("Save pins").click();
    await expect(page.getByText("Current saved order")).toBeVisible();
    await expect(page.getByText("Unavailable", { exact: true })).toBeVisible();
    await expect(page.getByText("alex/example")).toHaveCount(0);
    await expect(page.locator('a[href="/repos/8"]')).toHaveCount(0);
    await expect(page.getByText("lab/guide")).toBeVisible();
    await expect(page.getByText("Save pins")).toHaveCount(0);
    await page.getByText("Start again from saved order").click();
    await expect(page.getByText(/0 of 12 pinned/)).toBeVisible();
    await page.getByRole("button", { name: "Add lab/guide" }).click();
    await expect(page.getByText("Save pins")).toBeDisabled();
    expect(writes).toBe(1);
  });
}

test("loss of picker access clears selected names and controls", async ({ page }) => {
  await open(page, editor, {
    [editor]: send(sample.editor),
    "/library": send(sample.library),
    "/library/stars": (r) => failure(r, 403, "forbidden"),
  });
  await expect(page.getByText("alex/example")).toBeVisible();
  await page.getByRole("button", { name: "Starred", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("forbidden");
  await expect(page.getByText("alex/example")).toHaveCount(0);
  await expect(page.getByText("Save pins")).toHaveCount(0);
});

test("a pins-only profile keeps public order separate, a missing tab removes all details", async ({
  page,
}) => {
  await open(page, profile, {
    "/session": send(fixtures.logout),
    [profile]: send(person),
    [profile + "/pins"]: send(sample.guest_pins),
    [profile + "/repos"]: send(none),
    [profile + "/activity"]: (r) => failure(r, 404, "not_found"),
  });
  await expect(page.getByRole("listitem").first()).toContainText("example");
  await expect(page.getByText("Edit pins")).toHaveCount(0);
  await expect(page.getByText("Repositories (0)")).toBeVisible();
  await capture(page, "personal-profile");
  await page.getByText("Activity (0)").click();
  await expect(page.getByRole("alert")).toBeVisible();
  await expect(page.getByText(bio)).toHaveCount(0);
  await expect(page.locator('a[href="/repos/8"]')).toHaveCount(0);
});

test("pins withdrawal hides a previously authorized biography during the fresh check", async ({
  page,
}) => {
  const remove = Promise.withResolvers<void>(),
    verify = Promise.withResolvers<void>();
  let reads = 0;
  await open(page, profile, {
    [profile]: async (r) => {
      if (++reads === 1) return r.fulfill({ json: person });
      await verify.promise;
      return failure(r, 404, "not_found");
    },
    [profile + "/pins"]: async (r) => {
      await remove.promise;
      return failure(r, 404, "not_found");
    },
    [profile + "/repos"]: send({ ...fixtures.repos, next: null }),
  });
  await expect(page.getByText(bio)).toBeVisible();
  await expect(page.getByText("relay")).toBeVisible();
  remove.resolve();
  await expect(page.getByText(bio)).toHaveCount(0);
  await expect(page.getByText("relay")).toHaveCount(0);
  verify.resolve();
  await expect(page.getByRole("alert")).toContainText("not_found");
  expect(reads).toBe(2);
});

for (const available of [true, false]) {
  test(
    "profile recheck distinguishes " + (available ? "a transient withdrawal" : "an older host"),
    async ({ page }) => {
      let reads = 0,
        pinReads = 0;
      const missing = Promise.withResolvers<void>();
      await open(page, profile, {
        [profile]: (r) => r.fulfill({ json: { ...person, bio: ++reads === 1 ? "Old" : bio } }),
        [profile + "/pins"]: async (r) => {
          if (++pinReads !== 1) return r.fulfill({ json: sample.guest_pins });
          await missing.promise;
          return failure(r, 404, "not_found");
        },
        [profile + "/repos"]: send(none),
        "/schema": send({
          version: 1,
          operations: [
            { path: available ? "/people/{user}/pins" : "/people/{user}", method: "GET" },
          ],
        }),
      });
      await expect(page.getByText("Old", { exact: true })).toBeVisible();
      missing.resolve();
      await expect(page.getByText(bio)).toBeVisible();
      await expect(page.getByText(/Checking pin support/)).toHaveCount(0);
      expect([reads, pinReads]).toEqual([2, 1]);
      if (available) {
        await page.getByText("Retry", { exact: true }).click();
        await expect(page.getByRole("listitem")).toHaveCount(2);
      } else await expect(page.getByRole("alert")).toHaveCount(0);
      await expect(page.getByText("Edit pins")).toHaveAttribute("href", editor);
    },
  );
}

test("clear needs no public consent and a failed readback never repeats the save", async ({
  page,
}) => {
  let reads = 0,
    writes = 0;
  await open(page, editor, {
    [editor]: (r) => {
      if (r.request().method() === "POST") {
        expect(r.request().postDataJSON()).toEqual({
          version: "1",
          ids: "",
          confirm: "",
          request_id: expect.any(String),
        });
        writes++;
        return r.fulfill({ json: sample.saved });
      }
      reads++;
      return reads === 2
        ? failure(r, 503, "service_unavailable")
        : r.fulfill({ json: reads === 1 ? sample.editor : { items: [], version: 2 } });
    },
    "/library": send(sample.library),
  });
  for (const item of sample.editor.items)
    await page.getByRole("button", { name: "Remove " + item.owner + "/" + item.name }).click();
  await expect(page.getByRole("checkbox")).toHaveCount(0);
  await page.getByText("Save pins").click();
  await expect(page.getByText(/Save confirmed. Couldn’t refresh/)).toBeVisible();
  await page.getByRole("button", { name: "Retry", exact: true }).click();
  await expect(page.getByText(/0 of 12 pinned/)).toBeVisible();
  expect(writes).toBe(1);
});

test("a late biography cannot undo a denied pin recheck", async ({ page }) => {
  const pending = Promise.withResolvers<void>(),
    late = Promise.withResolvers<void>();
  let reads = 0;
  await open(page, profile, {
    [profile]: async (r) => {
      if (++reads > 1) return failure(r, 404, "not_found");
      pending.resolve();
      await late.promise;
      return r.fulfill({ json: person });
    },
    [profile + "/pins"]: async (r) => {
      await pending.promise;
      return failure(r, 404, "not_found");
    },
  });
  await expect(page.getByRole("alert")).toContainText("not_found");
  late.resolve();
  await fits(page);
  await expect(page.getByText(bio)).toHaveCount(0);
  expect(reads).toBe(2);
});
