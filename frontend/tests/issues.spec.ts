import { expect, test } from "@playwright/test";
import sample from "../../wiki/fixtures/collaboration.json" with { type: "json" };
import fixtures from "../../wiki/fixtures/responses.json" with { type: "json" };
import { capture, discussion, failure, fits, open, pull, repo } from "./fixtures";

const list = repo + "/issues";
const issue = list + "/1";
const second = { ...sample.created_issue, number: 2, title: "Verify staging" };
const third = { ...sample.created_issue, number: 3, title: "Nested", parent: 1, state: "closed" };
const options = { items: [third, second, sample.created_issue] };

test("issue filters stay local and survive direct links, history and empty results", async ({
  page,
}) => {
  let reads = 0;
  await open(page, list, {
    [list]: (route, query) => {
      expect(query.size).toBe(0);
      ++reads;
      return route.fulfill({ json: options });
    },
  });
  await expect(page.getByText(/Verify staging/)).toBeVisible();
  await expect(page.getByText(/Nested/)).toHaveCount(0);
  await page.getByText("Closed", { exact: true }).click();
  await expect(page.getByText(/Nested/)).toBeVisible();
  await page.getByText("Top level").click();
  await expect(page.getByText(/No issues match/)).toBeVisible();
  expect(reads).toBe(1);
  await page.getByText("Show all issues").click();
  await expect(page).toHaveURL(list + "?state=all&level=all");
  await page.reload();
  await expect(page.getByText(/Child of #1/)).toBeVisible();
  await capture(page, "issues");
  await page.getByText(/Clarify retry/).click();
  await page.goBack();
  await expect(page.getByText(/Nested/)).toBeVisible();
  await page.setViewportSize({ width: 320, height: 740 });
  await fits(page);
});

test("reader creates, discusses and exits deliberately after rejected and uncertain writes", async ({
  page,
}) => {
  const requests: Record<string, string>[] = [];
  const comments: typeof sample.issue.comments = [];
  await open(page, list, {
    [repo]: (route) =>
      route.fulfill({
        json: { ...fixtures.repo, role: "reader", can_push: false, can_administer: false },
      }),
    [list]: (route) => {
      if (route.request().method() === "GET") return route.fulfill({ json: { items: [] } });
      requests.push(route.request().postDataJSON());
      if (requests.length === 1) return route.abort();
      if (requests.length === 2) return failure(route, 403, "csrf_failed");
      return route.fulfill({ json: sample.created_issue });
    },
    [issue]: (route) => route.fulfill({ json: { ...sample.issue, comments } }),
    [issue + "/comments"]: (route) => {
      requests.push(route.request().postDataJSON());
      if (requests.length === 4) return failure(route, 400, "invalid_input");
      if (!comments.length) {
        comments.push(sample.issue_comment);
        return route.abort();
      }
      return route.fulfill({ json: sample.issue_comment });
    },
  });
  await expect(page.getByText("No issues yet")).toBeVisible();
  await page.getByText("New issue").click();
  await page.getByLabel("Title").fill(sample.issue.title);
  await page.getByLabel("Description").fill(sample.issue.body);
  await page.getByText("Cancel").click();
  await page.getByText("Stay").click();
  await expect(page.getByLabel("Title")).toHaveValue(sample.issue.title);
  await page.getByText("Create issue").click();
  await page.getByText("Retry creation").click();
  await expect(page.getByRole("alert")).toContainText("csrf_failed");
  await page.getByText("Retry creation").click();
  await expect(page.getByText(sample.issue.body)).toBeVisible();
  expect(requests[0]).toMatchObject({
    title: sample.issue.title,
    body: sample.issue.body,
    request_id: expect.any(String),
  });
  expect(requests[1]).toEqual(requests[0]);
  expect(requests[2]).toEqual(requests[0]);
  await expect(page.getByText("Close issue")).toHaveCount(0);
  await expect(page.getByText("Add relationship")).toHaveCount(0);
  const comment = page.getByLabel("Comment");
  await comment.fill("wrong");
  await page.getByText("Post comment").click();
  await expect(page.getByRole("alert")).toContainText("invalid_input");
  await expect(comment).toHaveValue("wrong");
  await comment.fill(sample.issue_comment.body);
  await page.getByText("Post comment").click();
  await page.getByText("Retry comment").click();
  await expect(page.getByText("Comment posted.")).toBeVisible();
  expect(requests[3]!.request_id).not.toBe(requests[4]!.request_id);
  expect(requests[4]).toEqual(requests[5]);
  await page.reload();
  await expect(page.getByText(sample.issue_comment.body)).toHaveCount(1);
});

test("relationship conflict, reciprocal removal, pull links and closed issues", async ({
  page,
}) => {
  const requests: Record<string, string>[] = [];
  const item = {
    ...sample.issue,
    children: [3],
    blocked_by: [2],
    pulls: [] as number[],
    parent: null as number | null,
  };
  await open(page, issue, {
    [list]: (route) => route.fulfill({ json: options }),
    [issue]: (route) => route.fulfill({ json: item }),
    [issue + "/links"]: (route) => {
      const body = route.request().postDataJSON();
      requests.push(body);
      if (requests.length === 1) return failure(route, 409, "relationship_conflict");
      if (body.kind === "parent") item.parent = 2;
      if (body.kind === "pull") item.pulls = [42];
      return route.fulfill({ json: sample.ack });
    },
    [list + "/2/links"]: (route) => {
      requests.push(route.request().postDataJSON());
      if (requests.length === 2) return route.abort();
      item.blocked_by = [];
      return route.fulfill({ json: sample.ack });
    },
    [list + "/3/links"]: (route) => {
      requests.push(route.request().postDataJSON());
      item.children = [];
      return route.fulfill({ json: sample.ack });
    },
    [issue + "/state"]: (route) => {
      item.state = route.request().postDataJSON().state;
      return route.fulfill({ json: sample.ack });
    },
    [pull + "/issues"]: (route) => route.fulfill({ json: sample.pull_issues }),
  });
  const filter = page.getByLabel("Filter by title or number");
  const pick = page.getByLabel("Issue", { exact: true });
  const add = page.getByText("Add relationship");
  await filter.fill("Nested");
  await pick.selectOption("3");
  await add.click();
  await expect(page.getByRole("alert")).toContainText("relationship_conflict");
  await expect(filter).toHaveValue("Nested");
  await page.getByLabel("Remove Blocked by #2").click();
  await expect(page.getByLabel("Remove Parent of #3")).toBeDisabled();
  await page.getByText(/Retry removing/).click();
  await expect(page.getByLabel("Remove Blocked by #2")).toHaveCount(0);
  expect(requests[1]).toMatchObject({ kind: "blocks", target: "1", action: "remove" });
  expect(requests[2]).toEqual(requests[1]);
  await page.getByLabel("Remove Parent of #3").click();
  await expect(page.getByLabel("Remove Parent of #3")).toHaveCount(0);
  expect(requests[3]).toMatchObject({ kind: "parent", target: "1", action: "remove" });
  await filter.fill("#2");
  await pick.selectOption("2");
  await add.click();
  await expect(page.getByLabel("Remove Child of #2")).toBeVisible();
  expect(requests[4]).toMatchObject({ kind: "parent", target: "2", action: "add" });
  await page.getByText("Close issue").click();
  await expect(page.getByText("Reopen issue")).toBeVisible();
  await page.getByLabel("Relationship", { exact: true }).selectOption("pull");
  await page.getByLabel("Pull request", { exact: true }).selectOption("42");
  await add.click();
  const back = page.getByRole("link", { name: /Update notes/ });
  await expect(back).toBeVisible();
  expect(requests[5]).toMatchObject({ kind: "pull", target: "42", action: "add" });
  await page.getByText("Reopen issue").click();
  await expect(page.getByText("Close issue")).toBeVisible();
  await back.click();
  await expect(page).toHaveURL(discussion);
  await page.getByText(/Clarify retry/).click();
  await expect(page).toHaveURL(issue);
  await expect(page.getByLabel("Remove Child of #2")).toBeVisible();
  await capture(page, "issue");
  await page.setViewportSize({ width: 320, height: 710 });
  await capture(page, "issue-phone");
});

test("role loss releases a locked attempt, hides management and retains an unrelated draft", async ({
  page,
}) => {
  let attempts = 0;
  await open(page, issue, {
    [repo]: (route) =>
      route.fulfill({
        json: {
          ...fixtures.repo,
          role: attempts > 1 ? "reader" : "writer",
          can_push: attempts <= 1,
          can_administer: false,
        },
      }),
    [issue + "/state"]: (route) =>
      ++attempts === 1 ? route.abort() : failure(route, 403, "forbidden"),
    [issue + "/comments"]: (route) => failure(route, 404, "repository_not_found"),
  });
  await page.getByLabel("Comment").fill("unsaved text");
  await page.getByText("Close issue").click();
  await page.getByText("Retry close issue").click();
  await expect(page.getByText("Close issue")).toHaveCount(0);
  await expect(page.getByText("Add relationship")).toHaveCount(0);
  await expect(page.getByText(/result is uncertain/)).toHaveCount(0);
  await expect(page.getByLabel("Comment")).toHaveValue("unsaved text");
  await page.getByText("Post comment").click();
  await expect(page.getByText("Repository unavailable")).toBeVisible();
  await expect(page.getByLabel("Comment")).toHaveCount(0);
  await expect(page.getByText(sample.issue.body)).toHaveCount(0);
});

test("a failed CSRF refresh keeps the original ID and a pending submit cannot duplicate it", async ({
  page,
}) => {
  let reads = 0;
  const posts: Record<string, string>[] = [];
  let release!: () => void;
  const waiting = new Promise<void>((resolve) => {
    release = resolve;
  });
  await open(page, issue, {
    "/session": (route) =>
      ++reads === 2
        ? failure(route, 503, "service_unavailable")
        : route.fulfill({ json: fixtures.session }),
    [issue + "/comments"]: async (route) => {
      posts.push(route.request().postDataJSON());
      if (posts.length === 1) {
        await waiting;
        return route.abort();
      }
      if (posts.length === 2) return failure(route, 403, "csrf_failed");
      return route.fulfill({ json: sample.issue_comment });
    },
  });
  const field = page.getByLabel("Comment");
  await field.fill(sample.issue_comment.body);
  await field.evaluate((element) => {
    const form = element.closest("form")!;
    form.requestSubmit();
    form.requestSubmit();
  });
  await expect(page.getByText("Posting…")).toBeDisabled();
  await expect.poll(() => posts.length).toBe(1);
  release();
  await page.getByText("Retry comment").click();
  await expect(page.getByText(/Could not refresh the session/)).toBeVisible();
  await expect(field).toHaveValue(sample.issue_comment.body);
  await page.getByRole("button", { name: "Retry", exact: true }).click();
  await expect(page.getByText(/Could not refresh the session/)).toHaveCount(0);
  await page.getByText("Retry comment").click();
  await expect(page.getByText("Comment posted.")).toBeVisible();
  expect(posts).toEqual([posts[0], posts[0], posts[0]]);
});

test("a pull with the same number remains eligible and a missing target unlocks the picker", async ({
  page,
}) => {
  const requests: Record<string, string>[] = [];
  await open(page, issue, {
    [issue]: (route) => route.fulfill({ json: { ...sample.issue, pulls: [] } }),
    [repo + "/pulls"]: (route) =>
      route.fulfill({ json: { items: [{ ...fixtures.pull, number: 1 }] } }),
    [list]: (route) => route.fulfill({ json: options }),
    [issue + "/links"]: (route) => {
      requests.push(route.request().postDataJSON());
      if (requests.length === 1) return route.abort();
      if (requests.length === 2) return failure(route, 404, "not_found");
      return route.fulfill({ json: sample.ack });
    },
  });
  const kind = page.getByLabel("Relationship", { exact: true });
  await kind.selectOption("pull");
  await page.getByLabel("Pull request", { exact: true }).selectOption("1");
  await page.getByText("Add relationship").click();
  await page.getByText(/Retry adding/).click();
  await expect(page.getByRole("alert")).toContainText("not_found");
  await kind.selectOption("blocks");
  await page.getByLabel("Issue", { exact: true }).selectOption("2");
  await page.getByText("Add relationship").click();
  await expect(page.getByText("Change confirmed.")).toBeVisible();
  expect(requests[0]).toMatchObject({ kind: "pull", target: "1" });
  expect(requests[1]).toEqual(requests[0]);
  expect(requests[2]).toMatchObject({ kind: "blocks", target: "2" });
  expect(requests[2]!.request_id).not.toBe(requests[1]!.request_id);
});
