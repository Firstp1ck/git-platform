import { test, expect, type Route, type Page } from "@playwright/test";
import c from "../../wiki/fixtures/community.json" with { type: "json" };
import f from "../../wiki/fixtures/responses.json" with { type: "json" };
import { capture, failure, fits, open, repo, pull } from "./fixtures";

const access = repo + "/community";
const list = repo + "/discussions";
const path = list + "/3";
const send = (json: unknown) => (r: Route) => r.fulfill({ json });
const button = (page: Page, name: string) => page.getByRole("button", { name, exact: true });
const visitor = {
  "/session": send({ ...f.session, user: "bob" }),
  [repo]: send({
    ...f.repo,
    visibility: "public",
    role: "visitor",
    can_collaborate: false,
    can_administer: false,
    can_push: false,
  }),
  [access]: send(c.community),
  [list]: send(c.topics),
  [path]: send(c.topic),
};
const uuid = expect.stringMatching(/^[a-f0-9-]{36}$/);

test("keyboard visitor starts a question, replays a lost response, replies and follows the answer", async ({
  page,
}) => {
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "clipboard", {
      value: {
        writeText: async (value: string) => {
          document.body.dataset.copied = value;
        },
      },
    });
  });
  const created: unknown[] = [];
  const replies: unknown[] = [];
  let replied = false;
  await open(page, list, {
    ...visitor,
    [list]: (r) => {
      if (r.request().method() === "GET") return send({ items: [], next: null })(r);
      created.push(r.request().postDataJSON());
      return created.length === 1 ? r.abort() : send(c.created)(r);
    },
    [path]: (r) =>
      send(
        replied ? c.topic : { ...c.topic, version: 0, replies: 0, messages: [], answer_id: null },
      )(r),
    [path + "/replies"]: (r) => {
      replies.push(r.request().postDataJSON());
      replied = true;
      return send(c.replied)(r);
    },
  });
  await expect(page.getByText("No discussions yet")).toBeVisible();
  await page.getByRole("link", { name: "New discussion" }).press("Enter");
  await expect(page.getByRole("heading", { name: "New discussion" })).toBeVisible();
  await page.getByLabel("Category").selectOption("qna");
  await page.getByLabel("Title").fill(c.create.title);
  await page.getByLabel("Message").fill(c.create.body);
  await page.keyboard.press("Tab");
  await page.keyboard.press("Tab");
  await expect(button(page, "Start discussion")).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.getByText(/result is uncertain/)).toBeVisible();
  await button(page, "Retry original post").press("Enter");
  await expect(page).toHaveURL(path);
  expect(created).toEqual([{ ...c.create, request_id: uuid }, created[0]]);
  await page.getByRole("textbox", { name: "Reply" }).fill(c.reply.body);
  await button(page, "Post reply").click();
  await expect(page).toHaveURL(path + "#reply-9");
  await expect(page.locator("#reply-9")).toBeFocused();
  expect(replies).toEqual([{ ...c.reply, request_id: uuid }]);
  await page.getByRole("link", { name: "Accepted answer" }).click();
  await expect(page.locator("#reply-9")).toBeFocused();
  await expect(page.getByText(c.reply.body, { exact: true })).toHaveCount(1);
  await button(page, "Copy link to reply #9").press("Enter");
  await expect(page.locator("body")).toHaveAttribute("data-copied", page.url());
  await expect(button(page, "Close discussion")).toHaveCount(0);
  await capture(page, "community-answer");
  await page.setViewportSize({ width: 320, height: 820 });
  await page.emulateMedia({ reducedMotion: "reduce" });
  await capture(page, "community-answer-mobile");
  await page.reload();
  await expect(page.locator("#reply-9")).toBeFocused();
});

test("filters and paging survive Back, phone navigation and guest sign-in preserve deep links", async ({
  page,
}) => {
  await page.setViewportSize({ width: 375, height: 820 });
  await open(page, repo + "/pulls", {
    ...visitor,
    "/session": send(f.logout),
    [access]: send(c.guest),
    [list]: (r, q) =>
      send(q.has("before") ? { items: [], next: null } : { ...c.topics, next: 3 })(r),
    [path]: send({ ...c.topic, can_reply: false, can_answer: false }),
  });
  await page.getByRole("button", { name: "More" }).press("Enter");
  await page.getByRole("link", { name: "Discussions", exact: true }).press("Enter");
  await page.getByLabel("Search titles").fill(" tests? ");
  await page.getByLabel("Category").selectOption("qna");
  await page.getByRole("combobox", { name: "State", exact: true }).selectOption("open");
  await button(page, "Filter").click();
  const filtered = list + "?q=tests%3F&category=qna&state=open";
  await expect(page).toHaveURL(filtered);
  await page.getByText("Older").click();
  await expect(page).toHaveURL(filtered + "&before=3");
  await expect(page.getByText("No matching discussions")).toBeVisible();
  await page.goBack();
  await expect(page.getByLabel("Search titles")).toHaveValue("tests?");
  await page.getByRole("link", { name: "Accepted answer" }).click();
  await expect(page.locator("#reply-9")).toBeFocused();
  await expect(page.getByRole("link", { name: "Sign in to reply" })).toHaveAttribute(
    "href",
    "/login?next=" + encodeURIComponent(path + "#reply-9"),
  );
  await expect(page.getByRole("textbox")).toHaveCount(0);
  await fits(page);
});

test("Q&A changes use current versions, redactions stay hidden and closed topics cannot receive replies", async ({
  page,
}) => {
  const writes: unknown[] = [];
  let value = { ...c.topic, can_moderate: true };
  let hidden = false;
  function change(r: Route) {
    const body = r.request().postDataJSON();
    writes.push(body);
    if (writes.length === 1) {
      value.version++;
      return failure(r, 409, "discussion_changed");
    }
    value.version++;
    if (body.state) value.state = body.state;
    else if (body.hidden) hidden = body.hidden === "true";
    else value.answer_id = Number(body.reply_id);
    return send(c.ok)(r);
  }
  await open(page, path, {
    [access]: send({ ...c.community, can_administer: true }),
    [path]: (r) =>
      send(
        hidden
          ? { ...c.hidden, version: value.version }
          : {
              ...value,
              answer_id: value.answer_id || null,
              can_reply: value.state === "open",
              replies: 2,
              messages: [
                ...c.topic.messages,
                { ...c.topic.messages[0], id: 10, body: "Alternative" },
              ],
            },
      )(r),
    [path + "/answer"]: change,
    [path + "/state"]: change,
    [path + "/moderate"]: change,
  });
  await button(page, "Replace answer").click();
  await expect(page.getByText("Rejected discussion_changed")).toBeVisible();
  await button(page, "Replace answer").click();
  await expect(page.getByRole("link", { name: "Accepted answer" })).toHaveAttribute(
    "href",
    path + "#reply-10",
  );
  await button(page, "Clear answer").click();
  await expect(page.getByRole("link", { name: "Accepted answer" })).toHaveCount(0);
  await page.locator("#reply-9").getByText("Mark as answer").click();
  await button(page, "Hide discussion and clear answer").click();
  await expect(page.getByText(c.reply.body)).toHaveCount(0);
  await button(page, "Restore discussion").click();
  await button(page, "Close discussion").click();
  await expect(page.getByRole("textbox", { name: "Reply" })).toHaveCount(0);
  await button(page, "Reopen discussion").click();
  await expect(page.getByRole("textbox", { name: "Reply" })).toBeVisible();
  expect(writes).toEqual([
    ...["10", "10", "", "9"].map((reply_id, i) => ({
      reply_id,
      request_id: uuid,
      version: String(2 + i),
    })),
    { reply_id: "", hidden: "true", version: "6", request_id: uuid },
    { reply_id: "", hidden: "false", version: "7", request_id: uuid },
    { state: "closed", version: "8", request_id: uuid },
    { state: "open", version: "9", request_id: uuid },
  ]);
});

test("private member must review a changed audience, and denial clears the draft", async ({
  page,
}) => {
  let version = 0;
  let denied = false;
  await open(page, path, {
    [access]: (r) =>
      send({
        ...c.community,
        can_post: !denied,
        can_propose: false,
        visibility: version ? "public" : "private",
        visibility_version: version,
      })(r),
    [path]: send(c.topic),
    [path + "/replies"]: (r) => {
      version++;
      return failure(r, 409, "visibility_changed");
    },
  });
  await page.getByRole("textbox", { name: "Reply" }).fill("Only for members");
  await button(page, "Post reply").click();
  await expect(button(page, "Post reply")).toBeDisabled();
  await button(page, "Accept public audience").click();
  await expect(page.getByRole("textbox", { name: "Reply" })).toHaveValue("Only for members");
  await expect(button(page, "Post reply")).toBeEnabled();
  denied = true;
  await button(page, "Refresh access").click();
  await expect(page.getByRole("textbox", { name: "Reply" })).toHaveCount(0);
  denied = false;
  await button(page, "Refresh access").click();
  await expect(page.getByRole("textbox", { name: "Reply" })).toHaveValue("");
});

test("outside participation is versioned, community activity pages link independently from Inbox", async ({
  page,
}) => {
  let saved = false;
  await open(page, repo + "/settings?tab=community", {
    [repo]: send({ ...f.repo, visibility: "public" }),
    [access]: (r) => {
      if (r.request().method() === "POST") {
        expect(r.request().postDataJSON()).toEqual({ ...c.settings, request_id: uuid });
        saved = true;
        return send(c.ok)(r);
      }
      return send({
        ...c.community,
        can_administer: true,
        outside: saved,
        can_propose: saved,
        version: Number(saved),
      })(r);
    },
    "/community-inbox": (r, q) =>
      send(q.has("before") ? { items: [], next: null } : { ...c.inbox, next: 4 })(r),
  });
  await page.getByLabel("Allow outside contributions").press("Space");
  await button(page, "Save community settings").click();
  await expect(page.getByText("Community settings saved.")).toBeVisible();
  await capture(page, "community-settings");
  await page.getByRole("link", { name: "Inbox", exact: true }).click();
  await page.getByRole("link", { name: "Community", exact: true }).click();
  await expect(page.getByRole("link", { name: /Discussion #3/ })).toHaveAttribute("href", path);
  await expect(page.getByRole("link", { name: /Pull request #42/ })).toHaveAttribute(
    "href",
    pull + "?tab=discussion",
  );
  await page.getByText("Older").click();
  await expect(page.getByText("No older activity")).toBeVisible();
  await page.getByText("Newest").click();
  await expect(page.getByText(/accepted your answer/)).toHaveCount(0);
  await expect(page.getByText(/replied to a discussion/)).toBeVisible();
});

test("an older host leaves ordinary PRs and notices available", async ({ page }) => {
  await open(page, list, { [list]: (r) => failure(r, 404, "not_found") });
  await expect(page.getByText(/older server/)).toBeVisible();
  await page.getByRole("link", { name: "Pull requests", exact: true }).click();
  await expect(page.getByRole("link", { name: /Update notes/ })).toBeVisible();
  await page.goto("/notifications?state=community");
  await expect(page.getByText(/older server/)).toBeVisible();
  await page.getByRole("navigation", { name: "Notifications" }).getByText("Inbox").click();
  await expect(page.getByRole("heading", { name: "Notifications" })).toBeVisible();
});

test("reply tombstones keep links, authors and timestamps, and restoration does not reselect the answer", async ({
  page,
}) => {
  let version = 2;
  let hidden = false;
  await open(page, path + "#reply-9", {
    [access]: send({ ...c.community, can_administer: true }),
    [path]: (r) =>
      send({
        ...(hidden ? c.moderated : c.topic),
        version,
        can_moderate: true,
        answer_id: version === 2 ? 9 : null,
      })(r),
    [path + "/moderate"]: (r) => {
      expect(r.request().postDataJSON()).toEqual({
        hidden: String(!hidden),
        reply_id: "9",
        version: String(version),
        request_id: uuid,
      });
      hidden = !hidden;
      version++;
      return send(c.ok)(r);
    },
  });
  const reply = page.getByRole("article", { name: "Reply #9" });
  await expect(reply).toBeFocused();
  await button(page, "Hide reply and clear answer").click();
  await expect(reply).toContainText("A moderator hid this reply.");
  await expect(reply).toContainText("alice");
  await expect(reply.locator("time")).toHaveAttribute("datetime", c.topic.messages[0]!.created_at);
  await expect(reply).not.toContainText(c.reply.body);
  await button(page, "Restore reply").click();
  await expect(reply).toContainText(c.reply.body);
  await expect(button(page, "Mark as answer")).toBeEnabled();
  await expect(page.getByRole("link", { name: "Accepted answer" })).toHaveCount(0);
});

test("an unanswered settings save locks against edits and retries the original version and ID", async ({
  page,
}) => {
  const writes: unknown[] = [];
  await open(page, repo + "/settings?tab=community", {
    [access]: (r) => {
      if (r.request().method() === "GET")
        return send({
          ...c.community,
          visibility: "private",
          can_propose: false,
          can_administer: true,
          outside: !!writes.length,
          version: writes.length ? 1 : 0,
        })(r);
      writes.push(r.request().postDataJSON());
      return writes.length === 1 ? r.abort() : send(c.ok)(r);
    },
  });
  const field = page.getByLabel("Allow outside contributions");
  await field.check();
  await button(page, "Save community settings").click();
  await expect(field).toBeDisabled();
  await button(page, "Refresh access").click();
  await button(page, "Retry original change").click();
  await expect(page.getByText("Community settings saved.")).toBeVisible();
  expect(writes).toEqual([{ ...c.settings, request_id: uuid }, writes[0]]);
  await expect(field).toBeChecked();
});

test("slow filters cannot replace newer results and long titles wrap with enlarged text", async ({
  page,
}) => {
  let finish!: () => void;
  const delay = new Promise<void>((resolve) => {
    finish = resolve;
  });
  await page.setViewportSize({ width: 320, height: 820 });
  await open(page, list, {
    ...visitor,
    [list]: async (r, q) => {
      if (q.get("q") === "first") await delay;
      return send({
        items: [
          {
            ...c.topics.items[0],
            title: q.get("q") === "second" ? "S".repeat(200) : "Earlier question",
          },
        ],
        next: null,
      })(r);
    },
  });
  await page.getByLabel("Search titles").fill("first");
  await button(page, "Filter").click();
  await expect(page).toHaveURL(list + "?q=first");
  await expect(page.getByText(/Loading discussions/)).toBeVisible();
  await page.getByLabel("Search titles").fill("second");
  await button(page, "Filter").click();
  await expect(page.getByText("S".repeat(200))).toBeVisible();
  finish();
  await page.evaluate(() => {
    document.documentElement.style.fontSize = "125%";
  });
  await fits(page);
  await expect(page.getByText("Earlier question")).toHaveCount(0);
});

test("closing a discussion preserves an uncertain reply and its request ID", async ({ page }) => {
  let closed = false;
  const attempts: unknown[] = [];
  await open(page, path, {
    ...visitor,
    [path]: (route) =>
      send(closed ? { ...c.topic, state: "closed", can_reply: false, can_answer: false } : c.topic)(
        route,
      ),
    [path + "/replies"]: (route) => {
      attempts.push(route.request().postDataJSON());
      return attempts.length === 1 ? route.abort() : send(c.replied)(route);
    },
  });
  const reply = page.getByRole("textbox", { name: "Reply" });
  await reply.fill("Keep this draft");
  await button(page, "Post reply").click();
  await expect(button(page, "Retry original post")).toBeVisible();
  closed = true;
  await button(page, "Refresh access").click();
  await expect(page.getByText("This discussion is closed to replies.")).toBeVisible();
  await expect(reply).toHaveValue("Keep this draft");
  await button(page, "Retry original post").click();
  await expect(page.getByText("Reply posted.")).toBeVisible();
  expect(attempts).toEqual([expect.objectContaining({ request_id: uuid }), attempts[0]]);
  await expect(reply).toHaveCount(0);
});

test("moderators can reopen a discussion without losing an unsent reply", async ({ page }) => {
  let closed = false;
  await open(page, path, {
    [access]: send({ ...c.community, can_administer: true }),
    [path]: (r) =>
      send({
        ...c.topic,
        can_moderate: true,
        state: closed ? "closed" : "open",
        can_reply: !closed,
        can_answer: !closed,
      })(r),
    [path + "/state"]: (r) => {
      closed = false;
      return send(c.ok)(r);
    },
  });
  const reply = page.getByRole("textbox", { name: "Reply" });
  await reply.fill("Still needed");
  closed = true;
  await button(page, "Refresh discussion").click();
  await button(page, "Reopen discussion").click();
  await expect(button(page, "Post reply")).toBeEnabled();
  await expect(reply).toHaveValue("Still needed");
});
