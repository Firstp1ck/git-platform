import { expect, test } from "@playwright/test";
import landing from "../../wiki/fixtures/landing.json" with { type: "json" };
import d from "../../wiki/fixtures/discovery.json" with { type: "json" };
import identity from "../../wiki/fixtures/identity.json" with { type: "json" };
import fixtures from "../../wiki/fixtures/responses.json" with { type: "json" };
import { open, repo, capture, fits, failure } from "./fixtures";
const projects = repo + "/projects",
  board = projects + "/15",
  targets = repo + "/project-targets";

test("create, replay a move without reverting a newer change and remove by keyboard", async ({
  page,
}) => {
  let state = structuredClone(d.project);
  const moves: Record<string, string>[] = [];
  await open(page, projects, {
    [projects]: (r) => {
      if (r.request().method() === "GET") return r.fulfill({ json: { items: [] } });
      return r.request().postDataJSON().name === "Existing"
        ? r.fulfill({ status: 409, json: d.duplicate_project })
        : r.fulfill({ json: d.project_created });
    },
    [board]: (r) => r.fulfill({ json: state }),
    [targets]: (r) => r.fulfill({ json: d.project_targets }),
    [board + "/items"]: (r) => {
      const body = r.request().postDataJSON();
      moves.push(body);
      if (moves.length === 1) return r.abort();
      if (moves.length === 2) state = structuredClone(d.project_after_replay);
      else state.items = state.items.filter((item) => item.kind !== body.kind);
      return r.fulfill({ json: d.project_move_replay });
    },
  });
  const project = page.getByLabel("Project name");
  await project.fill("Existing");
  await project.press("Enter");
  await expect(page.getByRole("alert")).toContainText(d.duplicate_project.detail);
  await expect(project).toHaveValue("Existing");
  await project.fill(d.project.name);
  await project.press("Enter");
  await expect(page).toHaveURL(board);
  const issue = page.getByRole("article").filter({ hasText: "Issue #1" });
  const column = issue.getByRole("combobox");
  await expect(column).toHaveValue("planned");
  await expect(page.getByRole("link", { name: "Honor Retry-After" })).toHaveAttribute(
    "href",
    repo + "/pulls/1",
  );
  await capture(page, "project");
  await column.press("ArrowDown");
  await expect(column).toHaveValue("active");
  await page.keyboard.press("Tab");
  await page.keyboard.press("Enter");
  await page.getByText("Retry board change").press("Enter");
  await expect(column).toHaveValue("done");
  await expect(issue).toBeFocused();
  expect(moves[0]).toEqual({
    kind: "issue",
    number: "1",
    column: "active",
    request_id: expect.any(String),
  });
  expect(moves[1]).toEqual(moves[0]);
  await page.setViewportSize({ width: 320, height: 750 });
  await page.emulateMedia({ reducedMotion: "reduce" });
  await capture(page, "project-phone");
  await column.press("End");
  await issue.getByRole("button").press("Enter");
  await expect(page.getByRole("heading", { name: /Done 0/ })).toBeFocused();
  expect(moves[2]?.column).toBe("none");
  expect(moves[2]?.request_id).not.toBe(moves[1]?.request_id);
  await fits(page);
});

test("overflow permits entry by number, access loss drops pending writes and picker", async ({
  page,
}) => {
  let writer = true;
  let attempt: unknown;
  await open(page, board, {
    [repo]: (r) => r.fulfill({ json: writer ? fixtures.repo : identity.downgraded_write_token }),
    [board]: (r) => r.fulfill({ json: d.project }),
    [targets]: (r, q) =>
      q.get("kind") === "pull"
        ? failure(r, 413, "limit_exceeded")
        : r.fulfill({ json: d.project_targets }),
    [board + "/items"]: (r) => {
      attempt = r.request().postDataJSON();
      return r.abort();
    },
  });
  await page.getByLabel("Item type").selectOption("pull");
  await page.getByLabel("Item number").fill("2");
  await page.getByLabel("Destination").selectOption("planned");
  await page.getByText("Add or move").click();
  await expect(page.getByText("Retry board change")).toBeVisible();
  expect(attempt).toMatchObject({ kind: "pull", number: "2", column: "planned" });
  writer = false;
  await page.getByLabel("Refresh access").click();
  await expect(page.getByText("reader", { exact: true })).toBeVisible();
  await expect(page.getByText("Retry board change")).toHaveCount(0);
  await expect(page.getByRole("combobox")).toHaveCount(0);
  await expect(page.getByText(/uncertain/)).toHaveCount(0);
  await page.getByRole("link", { name: "Check retry behavior" }).click();
  await expect(page).toHaveURL(repo + "/issues/1");
});

test("guest can open Projects from More and read the board without loading the picker", async ({
  page,
}) => {
  await page.setViewportSize({ width: 375, height: 740 });
  await open(page, repo, {
    "/session": (r) => r.fulfill({ json: fixtures.logout }),
    [repo]: (r) => r.fulfill({ json: { ...d.guest_resolve, id: 7 } }),
    [projects]: (r) => r.fulfill({ json: d.projects }),
    [board]: (r) => r.fulfill({ json: d.project }),
  });
  const more = page.getByRole("button", { name: "More" });
  await more.press("Enter");
  await page.getByRole("link", { name: "Projects" }).press("Enter");
  await expect(more).toHaveAttribute("aria-expanded", "false");
  await expect(more).toHaveAccessibleName("Projects, More");
  await expect(page.getByText("Create project")).toHaveCount(0);
  await page.getByText(d.project.name).click();
  await expect(page.getByRole("article")).toHaveCount(2);
  await expect(page.getByRole("combobox")).toHaveCount(0);
  await fits(page);
});

test("an unsaved destination survives a failed board refresh and recovery", async ({ page }) => {
  let offline = false;
  let snapshot = structuredClone(d.project);
  await open(page, board, {
    [board]: (r) =>
      offline ? failure(r, 503, "service_unavailable") : r.fulfill({ json: snapshot }),
    [targets]: (r) => r.fulfill({ json: d.project_targets }),
  });
  const column = page.getByLabel("Column for Issue #1");
  await column.selectOption("active");
  const other = page.getByLabel("Column for Pull request #1");
  await other.selectOption("none");
  await other.selectOption("active");
  offline = true;
  await page.getByRole("button", { name: "Refresh board" }).click();
  await expect(page.getByRole("alert")).toBeVisible();
  await expect(column).toBeDisabled();
  await expect(column).toHaveValue("active");
  offline = false;
  snapshot = structuredClone(d.project_after_replay);
  snapshot.items.find((item) => item.kind === "pull")!.column = "planned";
  await page.getByRole("button", { name: "Refresh board" }).click();
  await expect(page.locator("section[aria-labelledby=done] #issue-1")).toBeVisible();
  await expect(other).toHaveValue("planned");
  await expect(column).toBeEnabled();
  await expect(column).toHaveValue("active");
});

test("a replay clears only the submitted choice when a card has already moved back", async ({
  page,
}) => {
  let lost = true;
  await open(page, board, {
    [board]: (r) => r.fulfill({ json: d.project }),
    [targets]: (r) => r.fulfill({ json: d.project_targets }),
    [board + "/items"]: (r) => {
      if (!lost) return r.fulfill({ json: d.project_move_replay });
      lost = false;
      return r.abort();
    },
  });
  const column = page.getByLabel("Column for Issue #1");
  const other = page.getByLabel("Column for Pull request #1");
  await other.selectOption("none");
  await column.selectOption("active");
  const apply = page.getByRole("button", { name: "Apply change to Issue #1" });
  await apply.click();
  await page.getByText("Retry board change").click();
  await expect(page.getByText(/Change confirmed/)).toBeVisible();
  await expect(column).toHaveValue("planned");
  await expect(apply).toBeDisabled();
  await expect(other).toHaveValue("none");
});

test("board and picker distinguish PR lifecycle from column and issue state", async ({ page }) => {
  await open(page, board, {
    [board]: (r, q) => {
      expect(q.toString()).toBe("lifecycle=1");
      return r.fulfill({ json: landing.project_lifecycle });
    },
    [targets]: (r, q) => {
      expect(q.getAll("lifecycle")).toEqual(["1"]);
      return r.fulfill({
        json:
          q.get("kind") === "pull"
            ? landing.project_targets_lifecycle
            : landing.issue_targets_lifecycle,
      });
    },
  });
  await expect(page.getByText("Pull request #42 · merged")).toBeVisible();
  await expect(page.getByText("Pull request #41 · closed")).toBeVisible();
  await expect(page.getByText("Issue #1 · open")).toBeVisible();
  await page.getByLabel("Item type").selectOption("pull");
  await page.getByLabel("Title or number").selectOption({ label: "#42 · Update notes (merged)" });
  await capture(page, "lifecycle-board");
});

test("legacy board and picker retry once on 400 invalid_input and show unknown PR state", async ({
  page,
}) => {
  const calls: string[] = [];
  await open(page, board, {
    [board]: (r, q) => {
      calls.push(q.toString());
      return q.has("lifecycle") ? failure(r, 400, "invalid_input") : r.fulfill({ json: d.project });
    },
    [targets]: (r, q) => {
      calls.push(q.toString());
      return q.has("lifecycle")
        ? failure(r, 400, "invalid_input")
        : r.fulfill({
            json:
              q.get("kind") === "pull"
                ? { items: [{ ...landing.project_targets_lifecycle.items[0], state: "open" }] }
                : landing.issue_targets_lifecycle,
          });
    },
  });
  await expect(page.getByText("Pull request #1 · state unknown")).toBeVisible();
  await page.getByLabel("Title or number").selectOption("1");
  await page.getByLabel("Item type").selectOption("pull");
  await page
    .getByLabel("Title or number")
    .selectOption({ label: "#42 · Update notes (state unknown)" });
  expect(calls).toEqual([
    "lifecycle=1",
    "",
    "kind=issue&lifecycle=1",
    "kind=issue",
    "kind=pull&lifecycle=1",
    "kind=pull",
  ]);
});
test("other errors do not trigger a project compatibility fallback", async ({ page }) => {
  let count = 0;
  await open(page, board, {
    [board]: (r) => {
      count++;
      return failure(r, 409, "invalid_input");
    },
  });
  await expect(page.getByRole("alert")).toContainText("invalid_input");
  expect(count).toBe(1);
});
