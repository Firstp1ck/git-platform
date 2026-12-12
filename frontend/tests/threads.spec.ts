import { expect, test } from "@playwright/test";
import sample from "../../docs/fixtures/collaboration.json" with { type: "json" };
import fixtures from "../../docs/fixtures/responses.json" with { type: "json" };
import { capture, discussion, failure, fits, open, pull, repo } from "./fixtures";

const threads = pull + "/threads";
const next = "a".repeat(40);
const updated = { ...fixtures.files, revision: { ...fixtures.files.revision, base_oid: next } };

test("keyboard on old side and gutter on new side preview and post distinct anchors", async ({
  page,
}) => {
  const messages: (typeof sample.created_thread)[] = [];
  const attempts: Record<string, string>[] = [];
  await open(page, pull, {
    [threads]: (route) => {
      if (route.request().method() === "GET") return route.fulfill({ json: { items: messages } });
      attempts.push(route.request().postDataJSON());
      const saved = messages.length ? sample.created_thread : sample.old_thread;
      messages.push(saved);
      return route.fulfill({ json: saved });
    },
  });
  await page.getByLabel("Side", { exact: true }).focus();
  await page.keyboard.press("Home");
  await page.keyboard.press("Tab");
  await page.keyboard.type("99");
  await page.keyboard.press("Enter");
  await expect(page.getByRole("alert")).toContainText("numbered line");
  await page.getByLabel("Line", { exact: true }).fill("2");
  await page.keyboard.press("Enter");
  const draft = page.getByLabel("Thread message");
  await expect(draft).toBeFocused();
  await expect(page.getByText("before", { exact: true })).toBeVisible();
  await page.keyboard.type(sample.old_thread.body);
  await page.keyboard.press("Tab");
  await page.keyboard.press("Tab");
  await page.keyboard.press("Enter");
  await expect(page.getByText("View thread")).toBeVisible();
  await expect(page.getByRole("link", { name: /Old line 2/ })).toBeVisible();
  await page.locator(".added .numbers").last().click();
  await expect(page.getByText("after", { exact: true })).toBeVisible();
  await draft.fill(sample.created_thread.body);
  await capture(page, "line-draft");
  await page.getByText("Start thread").click();
  const link = page.getByRole("link", { name: /New line 2/ });
  await expect(link).toBeVisible();
  expect(attempts[0]).toEqual({
    path: "notes.txt",
    side: "old",
    line: "2",
    body: sample.old_thread.body,
    head_oid: fixtures.comment.head_oid,
    base_oid: fixtures.comment.base_oid,
    request_id: expect.any(String),
  });
  expect(attempts[1]).toMatchObject({ side: "new", line: "2", body: sample.created_thread.body });
  expect(attempts[0]!.request_id).not.toBe(attempts[1]!.request_id);
  await capture(page, "anchored");
  await page.setViewportSize({ width: 320, height: 720 });
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.getByRole("region").scrollIntoViewIfNeeded();
  await capture(page, "anchored-phone");
  await expect(page.getByRole("link", { name: /New line 2/ })).toBeInViewport();
  await link.click();
  await expect(page).toHaveURL(/tab=discussion&thread=5/);
  await expect(page.locator(".targeted")).toBeFocused();
  await expect(page.locator(".targeted")).toContainText(sample.created_thread.body);
  await fits(page);
  await page.goBack();
  await expect(link).toBeVisible();
});

test("a stale line draft requires reselection, uncertain retry uses the selected tips across later pushes", async ({
  page,
}) => {
  const attempts: Record<string, string>[] = [];
  let mode = "first";
  await open(page, pull, {
    [pull + "/files"]: (route) =>
      mode === "gone"
        ? failure(route, 409, "comparison_unavailable")
        : route.fulfill({ json: mode === "first" ? fixtures.files : updated }),
    [threads]: (route) => {
      if (route.request().method() === "GET") return route.fulfill({ json: { items: [] } });
      attempts.push(route.request().postDataJSON());
      if (attempts.length === 1) {
        mode = "moved";
        return route.fulfill({ status: 409, json: sample.errors.revision_changed });
      }
      if (attempts.length === 2) {
        mode = "gone";
        return route.abort();
      }
      return route.fulfill({ json: { ...sample.created_thread, base_oid: next } });
    },
  });
  await page.locator(".removed .numbers").first().click();
  const draft = page.getByLabel("Thread message");
  await draft.fill("keep this text");
  await page.getByText("Issues", { exact: true }).click();
  await page.getByText("Stay").click();
  await page.getByText("Start thread").click();
  await expect(page.getByText(/branches changed/i).first()).toBeVisible();
  await page.getByText("Refresh comparison").click();
  await expect(page.getByText(/Select a line from/)).toBeVisible();
  await expect(draft).toHaveValue("keep this text");
  await expect(page.getByText("Start thread")).toBeDisabled();
  await page.locator(".added .numbers").last().click();
  await expect(draft).toHaveValue("keep this text");
  await page.getByText("Start thread").click();
  await expect(page.getByText("Retry thread")).toBeVisible();
  await expect(page.getByText("Discuss line")).toBeDisabled();
  await page.getByText("Refresh comparison").click();
  await expect(page.getByText(/comparison_unavailable/)).toBeVisible();
  await page.getByText(/Discussion \(/).click();
  await page.getByText(/Changed files/).click();
  await page.getByText("Retry thread").click();
  await expect(page.getByText("View thread")).toBeVisible();
  expect(attempts[0]).toMatchObject({ side: "old", base_oid: fixtures.comment.base_oid });
  expect(attempts[1]).toMatchObject({ side: "new", base_oid: next, body: "keep this text" });
  expect(attempts[1]!.request_id).not.toBe(attempts[0]!.request_id);
  expect(attempts[2]).toEqual(attempts[1]);
});

test("historical discussion survives unavailable comparisons, retries replies and allows author management", async ({
  page,
}) => {
  const thread = {
    ...sample.created_thread,
    author: "lab",
    replies: [] as (typeof sample.reply)[],
  };
  let gone = false;
  const attempts: Record<string, string>[] = [];
  await open(page, discussion + "&thread=5", {
    [repo]: (route) =>
      route.fulfill({
        json: { ...fixtures.repo, role: "reader", can_push: false, can_administer: false },
      }),
    [pull + "/files"]: (route) =>
      gone ? failure(route, 409, "comparison_unavailable") : route.fulfill({ json: updated }),
    [threads]: (route) => route.fulfill({ json: { items: [sample.old_thread, thread] } }),
    [threads + "/5/state"]: (route) => {
      thread.state = route.request().postDataJSON().state;
      return route.fulfill({ json: sample.ack });
    },
    [threads + "/5/replies"]: (route) => {
      attempts.push(route.request().postDataJSON());
      if (attempts.length === 1) return route.abort();
      thread.replies.push(sample.reply);
      return route.fulfill({ json: sample.reply });
    },
  });
  const current = page.locator(".targeted");
  await expect(current).toBeFocused();
  await expect(page.getByText("Outdated")).toHaveCount(2);
  await expect(page.getByText("Resolve thread")).toHaveCount(1);
  await current.getByText("View current file").click();
  await expect(page.getByRole("region")).toBeVisible();
  await expect(page.locator(".anchor-note")).toHaveCount(0);
  await page.goBack();
  await current.getByText("Resolve thread").click();
  await expect(current.getByText("Resolved")).toBeVisible();
  await current.getByText("Reply", { exact: true }).click();
  const draft = current.getByLabel("Reply to thread #5");
  await draft.fill(sample.reply.body);
  await page.getByText("Inbox").click();
  await page.getByText("Stay").click();
  await current.getByText("Post reply").click();
  await expect(current.getByText("Retry reply")).toBeVisible();
  gone = true;
  await page.getByText("Refresh comparison").click();
  await expect(current.getByText(/comparison unavailable/)).toBeVisible();
  await expect(page.getByText("Outdated")).toHaveCount(0);
  await expect(page.getByText("View current file")).toHaveCount(0);
  await current.getByText("Retry reply").click();
  await expect(current.getByText(sample.reply.body)).toBeVisible();
  await expect(current.getByText("Resolved")).toBeVisible();
  expect(attempts[0]).toEqual(attempts[1]);
  await capture(page, "historical");
  await current.getByText("Reopen thread").click();
  await expect(current.getByText("Open", { exact: true })).toBeVisible();
  await page.setViewportSize({ width: 320, height: 640 });
  await fits(page);
  await page.reload();
  await expect(current.getByText(sample.reply.body)).toHaveCount(1);
  await expect(current).toBeInViewport();
});

test("missing thread and metadata-only changes give no false line target", async ({ page }) => {
  await open(page, discussion + "&thread=12", {
    [pull + "/patch"]: (route) =>
      route.fulfill({ json: { kind: "text", text: "old mode 100644\nnew mode 100755\n" } }),
  });
  await expect(page.getByText(/thread is unavailable/)).toBeVisible();
  await page.getByText("Show discussion").click();
  await page.getByText(/Changed files/).click();
  await expect(page.getByRole("region")).toContainText("old mode");
  await expect(page.getByText("Discuss line")).toHaveCount(0);
});

test("rejected management rights leave the reader's unsent reply available until sign-out", async ({
  page,
}) => {
  let writer = true;
  await open(page, discussion + "&thread=5", {
    [repo]: (route) =>
      route.fulfill({
        json: {
          ...fixtures.repo,
          role: writer ? "writer" : "reader",
          can_push: writer,
          can_administer: false,
        },
      }),
    [threads]: (route) => route.fulfill({ json: sample.threads }),
    [threads + "/5/state"]: (route) => {
      writer = false;
      return failure(route, 403, "forbidden");
    },
    "/logout": (route) => route.fulfill({ json: fixtures.logout }),
  });
  await page.getByText("Reply", { exact: true }).click();
  const draft = page.getByLabel("Reply to thread #5");
  await draft.fill("unsent private reply");
  await page.getByText("Resolve thread").click();
  await expect(page.getByText("Resolve thread")).toHaveCount(0);
  await expect(draft).toHaveValue("unsent private reply");
  await page.getByText("Sign out").click();
  await expect(page.getByLabel("Username")).toBeVisible();
  await expect(page.getByText(/unsent private reply/)).toHaveCount(0);
  await expect(draft).toHaveCount(0);
});

test("long line anchors and historical context reflow at 200% zoom", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 820 });
  const item = {
    ...sample.created_thread,
    excerpt: "a".repeat(1000),
    path: "src/" + "x".repeat(250),
  };
  await open(page, discussion + "&thread=5", {
    [threads]: (route) => route.fulfill({ json: { items: [item] } }),
  });
  await expect(page.locator(".targeted")).toContainText(item.excerpt);
  await page.evaluate(() => {
    document.body.style.zoom = "200%";
  });
  await fits(page);
  await page.getByText("Reply", { exact: true }).click();
  await expect(page.getByLabel("Reply to thread #5")).toBeFocused();
});

test("demotion while opening a pull request hides submission and preserves the private draft", async ({
  page,
}) => {
  let role = "writer";
  await open(page, repo + "/pulls/new", {
    [repo]: (route) =>
      route.fulfill({
        json: { ...fixtures.repo, role, can_push: role === "writer", can_administer: false },
      }),
    [repo + "/pulls"]: (route) => {
      role = "reader";
      return failure(route, 403, "forbidden");
    },
  });
  await page.getByLabel("Title").fill("Fix retry handling");
  await page.getByLabel("Description").fill("Do not lose this description");
  await page.getByText("Create pull request").click();
  await expect(page.getByRole("alert")).toContainText("forbidden");
  await expect(page.getByText("Create pull request")).toHaveCount(0);
  await expect(page.getByLabel("Title")).toHaveValue("Fix retry handling");
  await expect(page.getByLabel("Description")).toHaveValue("Do not lose this description");
});
