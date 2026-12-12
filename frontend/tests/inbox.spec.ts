import { expect, test } from "@playwright/test";
import sample from "../../docs/fixtures/collaboration.json" with { type: "json" };
import { capture, discussion, failure, open, pull } from "./fixtures";

const inbox = "/notifications";
const state = inbox + "/12/state";
const thread = sample.notifications.items[0]!;
const issue = {
  ...thread,
  id: 11,
  title: "An issue",
  number: 1,
  kind: "issue_comment",
  thread_id: null,
};

test("cursor paging and deep links leave notifications unread, Done and Restore refresh server state", async ({
  page,
}) => {
  const writes: Record<string, string>[] = [];
  let current = "inbox";
  await open(page, "/", {
    [inbox]: (route, params) => {
      const view = params.get("state");
      expect(["inbox", "done"]).toContain(view);
      if (params.has("before")) {
        expect(params.get("before")).toBe("12");
        return route.fulfill({ json: { items: [issue], next: null } });
      }
      return route.fulfill({
        json:
          view === current
            ? {
                ...sample.inbox_cursor_example,
                items: [{ ...thread, state: current }],
                next: view === "inbox" ? 12 : null,
              }
            : { items: [], next: null },
      });
    },
    [state]: (route) => {
      writes.push(route.request().postDataJSON());
      current = writes.at(-1)!.state!;
      if (writes.length === 1) return route.abort();
      return route.fulfill({ json: sample.ack });
    },
    [pull + "/threads"]: (route) => route.fulfill({ json: sample.threads }),
  });
  await page.getByRole("banner").getByText("Inbox").click();
  await page.getByText("Older").click();
  await expect(page).toHaveURL(inbox + "?state=inbox&before=12");
  await page.getByText(/An issue/).click();
  await expect(page.getByText(sample.issue.body)).toBeVisible();
  await page.goBack();
  await page.getByText("Newest").click();
  await page.getByText(/Update notes/).click();
  await expect(page).toHaveURL(discussion + "&thread=5");
  await expect(page.locator(".targeted")).toBeFocused();
  expect(writes).toHaveLength(0);
  await page.goBack();
  const done = page.getByRole("button", { name: "Done", exact: true });
  await done.focus();
  await page.keyboard.press("Enter");
  await expect(done).toBeDisabled();
  await page.getByText(/Retry Done/).click();
  await expect(page.getByText("Your inbox is empty")).toBeVisible();
  expect(writes[0]).toEqual(writes[1]);
  await page.getByRole("link", { name: "Done" }).click();
  await page.getByText("Restore").click();
  await expect(page.getByText("Nothing marked done")).toBeVisible();
  expect(writes[2]!.request_id).not.toEqual(writes[1]!.request_id);
  expect(writes[2]!.state).toBe("inbox");
  await page.getByRole("navigation", { name: "Notifications" }).getByText("Inbox").click();
  await expect(page.getByText(/Update notes/)).toBeVisible();
  await capture(page, "inbox");
});

test("revoked replay drops stale rows and receipts, leaving other notices usable at 320px", async ({
  page,
}) => {
  let attempts = 0;
  await page.setViewportSize({ width: 320, height: 710 });
  await open(page, inbox, {
    [inbox]: (route) =>
      route.fulfill({
        json: {
          items: [
            ...(attempts < 2 ? [thread] : []),
            { ...issue, title: "a".repeat(200), repo: "n".repeat(64) },
          ],
          next: null,
        },
      }),
    [state]: (route) => (++attempts === 1 ? route.abort() : failure(route, 404, "not_found")),
    [inbox + "/11/state"]: (route) => failure(route, 404, "not_found"),
  });
  const done = page.getByRole("button", { name: "Done", exact: true });
  await done.first().click();
  await expect(done.last()).toBeDisabled();
  await page.getByText(/Retry Done/).click();
  await expect(page.getByText(/Update notes/)).toHaveCount(0);
  await expect(page.getByText(/result is uncertain/)).toHaveCount(0);
  await expect(done).toBeEnabled();
  await capture(page, "inbox-phone");
});
