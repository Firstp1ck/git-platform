import { test, expect, type Page } from "@playwright/test";
import s from "../../docs/fixtures/landing.json" with { type: "json" };
import f from "../../docs/fixtures/responses.json" with { type: "json" };
import identity from "../../docs/fixtures/identity.json" with { type: "json" };
import { open, pull, repo, capture, failure, fits } from "./fixtures";

const tab = pull + "?tab=merge";
const review = pull + "/review";
const merges = repo + "/merges";
const pin = {
  generation: "2",
  base_oid: f.files.revision.base_oid,
  head_oid: f.files.revision.head_oid,
};
const uuid = expect.stringMatching(/^[0-9a-f-]{36}$/);
function button(page: Page, name: string) {
  return page.getByRole("button", { name, exact: true });
}
test("review links preserve file, draft and Back. A new generation requires a fresh comparison", async ({
  page,
}) => {
  let summary = s.reviewer;
  const writes: unknown[] = [];
  await open(page, pull, {
    [review]: (r) => r.fulfill({ json: summary }),
    [pull + "/decisions"]: (r) => {
      writes.push(r.request().postDataJSON());
      if (writes.length === 1) {
        summary = { ...summary, generation: 3, decisions: [], checks: [] };
        return r.fulfill({ status: 409, json: s.state_changed });
      }
      return r.fulfill({ json: s.ack });
    },
  });
  await expect(page.getByRole("region")).toContainText("+after");
  await page.getByRole("link", { name: "Review and merge" }).press("Enter");
  await expect(page).toHaveURL(tab + "&path=notes.txt");
  await page
    .getByRole("combobox", { name: "Decision", exact: true })
    .selectOption("request_changes");
  const field = page.getByLabel("Review message");
  await expect(button(page, "Submit decision")).toBeDisabled();
  await field.fill("Please test the redirect.");
  await page.goBack();
  await expect(page.getByRole("region")).toContainText("+after");
  await page.goForward();
  await expect(field).toHaveValue("Please test the redirect.");
  await page.getByRole("link", { name: "Issues", exact: true }).click();
  await button(page, "Stay").press("Enter");
  await button(page, "Submit decision").click();
  await expect(page.getByRole("alert").filter({ hasText: "generation changed" })).toBeVisible();
  await expect(button(page, "Submit decision")).toBeDisabled();
  await button(page, "Refresh comparison").click();
  await expect(field).toHaveValue("Please test the redirect.");
  await button(page, "Submit decision").click();
  await expect(page.getByText("Decision recorded.")).toBeVisible();
  await page.getByRole("combobox", { name: "Decision", exact: true }).selectOption("withdraw");
  await button(page, "Submit decision").click();
  await expect(page.getByText("Decision recorded.")).toBeVisible();
  expect(writes).toEqual([
    { ...pin, decision: "request_changes", body: "Please test the redirect.", request_id: uuid },
    {
      ...pin,
      generation: "3",
      decision: "request_changes",
      body: "Please test the redirect.",
      request_id: uuid,
    },
    { ...pin, generation: "3", decision: "withdraw", body: "", request_id: uuid },
  ]);
});

test("old server shows unknown state and leaves discussion and files usable", async ({ page }) => {
  await open(page, repo + "/pulls", {
    [repo + "/pulls"]: (r) => r.fulfill({ json: { items: [s.legacy_pull] } }),
    [pull]: (r) => r.fulfill({ json: { ...s.legacy_pull, comments: [] } }),
    [review]: (r) => failure(r, 404, "not_found"),
    [pull + "/comments"]: (r) => r.fulfill({ json: f.comment }),
  });
  await expect(page.getByText(/state unknown/)).toBeVisible();
  await page.getByText("#42 Update notes").click();
  await expect(page.getByRole("region")).toContainText("+after");
  await page.getByRole("link", { name: "Review and merge" }).click();
  await expect(button(page, "Refresh review")).toBeVisible();
  await expect(button(page, "Merge now")).toHaveCount(0);
  await page.getByRole("link", { name: /^Discussion \(/ }).click();
  await page.getByLabel("Comment").fill(f.comment.body);
  await button(page, "Post comment").click();
  await expect(page.getByText("Comment posted.")).toBeVisible();
});

test("blocked review lists objectors and missing checks. Paging marks old votes and reports historical", async ({
  page,
}) => {
  const calls: string[] = [];
  const long = "fix/" + "test".repeat(44);
  await open(page, tab, {
    [pull]: (r) => r.fulfill({ json: { ...f.detail, head: long } }),
    [review]: (r) =>
      r.fulfill({
        json: {
          ...s.blocked,
          policy: { ...s.policy, checks: ["lint", "tests"] },
          checks: [
            ...s.blocked.checks,
            { ...s.blocked.checks[0], name: "package", status: "cancelled" },
          ],
        },
      }),
    [pull + "/reviews"]: (r, q) => {
      calls.push(q.toString());
      return r.fulfill({
        json: q.has("before")
          ? { ...s.reviews, items: s.reviews.items.map((item) => ({ ...item, generation: 1 })) }
          : s.withdrawal,
      });
    },
    [pull + "/checks"]: (r) => {
      calls.push("checks");
      return r.fulfill({
        json: {
          ...s.checks,
          items: s.checks.items.map((item) => ({ ...item, head_oid: "c".repeat(40) })),
        },
      });
    },
  });
  await expect(page.locator(".readiness")).toContainText("alex");
  await expect(page.getByText("missing", { exact: true })).toBeVisible();
  await expect(page.getByText("Optional manual checks")).toBeVisible();
  await expect(button(page, "Add to queue")).toBeDisabled();
  await capture(page, "merge-blocked");
  await page.evaluate(() => {
    document.body.style.zoom = "200%";
  });
  await fits(page);
  await page.evaluate(() => {
    document.body.style.zoom = "";
  });
  await page.setViewportSize({ width: 320, height: 720 });
  await page.emulateMedia({ reducedMotion: "reduce" });
  await capture(page, "merge-blocked-320");
  expect(calls).toEqual([]);
  await button(page, "Show decision history").click();
  await button(page, "Older decision history").click();
  await expect(page.getByText("Please cover the retry limit.")).toBeVisible();
  await button(page, "Show check history").click();
  await expect(page.getByText("Historical", { exact: true })).toHaveCount(4);
  expect(calls).toEqual(["", "before=9", "checks"]);
  await fits(page);
});

test("uncertain queue retries identical fields after a push. Receipt requires separate verification", async ({
  page,
}) => {
  let summary: unknown = s.review;
  let lookup: unknown = null;
  const writes: unknown[] = [];
  await open(page, tab, {
    [review]: (r) => r.fulfill({ json: summary }),
    [pull + "/queue"]: (r) => {
      writes.push(r.request().postDataJSON());
      if (writes.length === 1) return failure(r, 503, "service_unavailable");
      return r.fulfill({ json: s.accepted });
    },
    [merges + "/23"]: (r) =>
      lookup ? r.fulfill({ json: lookup }) : failure(r, 503, "service_unavailable"),
  });
  await expect(button(page, "Merge now")).toBeDisabled();
  await page.getByLabel("Method").selectOption("squash");
  const queue = button(page, "Add to queue");
  await queue.press("Enter");
  await expect(button(page, "Cancel")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(queue).toBeFocused();
  await queue.press("Enter");
  await page.evaluate(() => window.scrollTo(0, 0));
  await capture(page, "merge-confirm");
  await button(page, "Confirm add to queue").press("Enter");
  const retry = button(page, "Retry add to queue");
  await expect(retry).toBeEnabled();
  await expect(queue).toBeDisabled();
  summary = { ...s.review, revision: { ...s.review.revision, head_oid: "a".repeat(40) } };
  await button(page, "Refresh review").click();
  await expect(page.getByText(/generation changed/)).toBeVisible();
  await retry.click();
  await expect(page.getByRole("alert").filter({ hasText: "Status unknown" })).toBeVisible();
  await expect(page.getByText("Receipt for attempt #23")).toBeVisible();
  await expect(page.getByText("Merge verified")).toHaveCount(0);
  expect(writes).toEqual([{ ...pin, method: "squash", request_id: uuid }, writes[0]]);
  lookup = s.squash;
  summary = s.missing_source;
  await button(page, "Refresh attempt").click();
  await expect(page.getByText("Merge verified")).toBeVisible();
  await expect(page.getByText(s.squash.result.tree)).toBeVisible();
  await expect(button(page, "Copy parent 1")).toBeVisible();
  await expect(button(page, "Copy parent 2")).toHaveCount(0);
  lookup = s.unverifiable;
  await button(page, "Refresh attempt").click();
  await expect(page.getByText("Merge evidence missing or unreadable")).toBeVisible();
  await expect(page.getByText("Current reachability unknown.")).toBeVisible();
});

test("lookup, attempt history, verified parents and reachability remain separate from the PR record", async ({
  page,
}) => {
  await page.setViewportSize({ width: 375, height: 800 });
  await open(page, tab, {
    [pull + "/files"]: (r) => failure(r, 409, "comparison_unavailable"),
    [review]: (r) => r.fulfill({ json: s.missing_source }),
    [pull + "/runner-checks"]: (r) =>
      r.fulfill({ json: { generation: s.missing_source.generation, revision: null, items: [] } }),
    [merges]: (r, q) =>
      r.fulfill({
        json: q.has("before") ? { items: [], next: null } : { ...s.attempts, next: 23 },
      }),
    [merges + "/24"]: (r) =>
      r.fulfill({ json: { ...s.merge, result: { ...s.merge.result, reachable: false } } }),
    [merges + "/23"]: (r) => r.fulfill({ json: s.recovery }),
  });
  await expect(page.getByText("Merge verified")).toBeVisible();
  await capture(page, "merge-evidence-375");
  await page.getByLabel("Attempt ID").fill("24");
  await button(page, "Look up attempt").click();
  await expect(page.getByText("No longer reachable from the current target.")).toBeVisible();
  await expect(button(page, "Copy parent 2").locator("..")).toContainText(pin.head_oid);
  await button(page, "Show repository attempts").click();
  const row = page.locator(".merge-row").filter({ hasText: "Inspect #23" });
  await expect(row.getByRole("link", { name: "PR #42" })).toHaveAttribute("href", tab);
  await button(page, "Inspect #23").click();
  await expect(page.getByRole("alert")).toContainText("Contact the operator with attempt #23");
  await button(page, "Older repository attempts").click();
  await expect(page.getByText("No records on this page.")).toBeVisible();
  await fits(page);
});

test("permission checks suspend actions, preserve retries on failure and clear only confirmed losses", async ({
  page,
}) => {
  let state = "owner";
  let summary = { ...s.reviewer, can_report: true };
  let release!: () => void;
  const wait = new Promise<void>((resolve) => {
    release = resolve;
  });
  const writes: unknown[] = [];
  await open(page, tab, {
    [repo]: async (r) => {
      if (state === "failed") {
        await wait;
        return failure(r, 503, "service_unavailable");
      }
      return r.fulfill({ json: state === "reader" ? identity.downgraded_write_token : f.repo });
    },
    [review]: (r) => r.fulfill({ json: summary }),
    [pull + "/checks"]: (r) => {
      writes.push(r.request().postDataJSON());
      return r.abort();
    },
    [pull + "/decisions"]: (r) => r.abort(),
  });
  const message = page.getByLabel("Review message");
  await message.fill("Keep this review");
  await page.getByRole("combobox", { name: "Required check", exact: true }).selectOption("tests");
  await page.getByLabel("Manual result").selectOption("success");
  await button(page, "Report manual check").click();
  const retry = button(page, "Retry manual check");
  await expect(retry).toBeEnabled();
  state = "failed";
  await button(page, "Refresh access").click();
  try {
    await expect(page.getByText("Checking permissions…")).toBeVisible();
    await expect(retry).toBeDisabled();
  } finally {
    release();
  }
  await expect(page.getByText(/Could not refresh permissions/)).toBeVisible();
  await expect(retry).toBeDisabled();
  state = "owner";
  await button(page, "Retry").click();
  await retry.click();
  await expect(retry).toBeEnabled();
  expect(writes).toEqual([
    { ...pin, name: "tests", status: "success", request_id: uuid },
    writes[0],
  ]);
  summary = { ...summary, can_report: false };
  await button(page, "Refresh review").click();
  await expect(retry).toHaveCount(0);
  await expect(message).toHaveValue("Keep this review");
  await button(page, "Submit decision").click();
  await expect(button(page, "Retry decision")).toBeEnabled();
  state = "reader";
  await button(page, "Refresh access").click();
  await expect(button(page, "Retry decision")).toHaveCount(0);
  await expect(message).toHaveCount(0);
  await page.getByRole("link", { name: /^Discussion \(/ }).click();
  await page.getByLabel("Comment").fill("Still a member");
  state = "owner";
  await button(page, "Refresh access").click();
  await page.getByRole("link", { name: "Review and merge" }).click();
  await expect(message).toHaveValue("");
  await expect(page.getByText(/result is uncertain/)).toHaveCount(0);
});

test("recovery is a definite refusal, and lost manager permission clears an uncertain publication", async ({
  page,
}) => {
  let summary = { ...s.review, blockers: [] as string[] };
  let sends = 0;
  await open(page, tab, {
    [review]: (r) => r.fulfill({ json: summary }),
    [pull + "/merge"]: (r) => {
      expect(r.request().postDataJSON()).toEqual({ ...pin, method: "merge", request_id: uuid });
      return ++sends === 1
        ? r.fulfill({ status: 503, json: s.recovery_required })
        : r.fulfill({ status: 503, body: "not JSON" });
    },
  });
  await button(page, "Merge now").click();
  await button(page, "Confirm merge now").click();
  await expect(page.getByText(/recover repository #7/)).toBeVisible();
  await expect(page.getByText(/result is uncertain/)).toHaveCount(0);
  await button(page, "Merge now").click();
  await button(page, "Confirm merge now").click();
  await expect(button(page, "Retry merge now")).toBeEnabled();
  summary = { ...summary, can_manage: false };
  await button(page, "Refresh review").click();
  await expect(button(page, "Retry merge now")).toHaveCount(0);
  await expect(button(page, "Report manual check")).toBeEnabled();
  await expect(page.getByText(/result is uncertain/)).toHaveCount(0);
});

test("close, reopen and cancel work without a file preview or live branches", async ({ page }) => {
  let summary: unknown = {
    ...s.review,
    revision: null,
    blockers: ["comparison_unavailable", "active_attempt"],
    attempt: s.waiting,
  };
  const writes: unknown[] = [];
  await open(page, tab, {
    [review]: (r) => r.fulfill({ json: summary }),
    [pull + "/files"]: (r) => failure(r, 413, "limit_exceeded"),
    [merges + "/23/cancel"]: (r) => {
      writes.push(r.request().postDataJSON());
      summary = {
        ...s.review,
        revision: null,
        blockers: ["comparison_unavailable"],
        attempt: { ...s.waiting, status: "cancelled" },
      };
      return r.fulfill({ json: s.ack });
    },
    [pull + "/state"]: (r) => {
      const body = r.request().postDataJSON();
      writes.push(body);
      summary = body.state === "closed" ? s.closed : { ...s.review, generation: 3 };
      return r.fulfill({ json: s.ack });
    },
  });
  await button(page, "Cancel attempt").click();
  await button(page, "Confirm cancel attempt").click();
  await expect(page.getByText("Attempt #23 · cancelled")).toBeVisible();
  await button(page, "Close pull request").click();
  await button(page, "Confirm close pull request").click();
  await button(page, "Reopen pull request").click();
  await button(page, "Confirm reopen pull request").click();
  await expect(page.getByText("Generation 3", { exact: true })).toBeVisible();
  expect(writes).toEqual([
    { request_id: uuid },
    { request_id: uuid, state: "closed", generation: "2" },
    { request_id: uuid, state: "open", generation: "2" },
  ]);
});

test("attempt confirmation is cancelled by changed tips and repository denial removes the private panel", async ({
  page,
}) => {
  let changed = false,
    denied = false;
  await open(page, tab, {
    [review]: (r) =>
      denied
        ? failure(r, 404, "repository_not_found")
        : r.fulfill({
            json: changed
              ? { ...s.review, revision: { ...s.review.revision, base_oid: "f".repeat(40) } }
              : s.review,
          }),
  });
  await button(page, "Add to queue").click();
  await expect(button(page, "Confirm add to queue")).toBeEnabled();
  changed = true;
  await button(page, "Refresh review").click();
  await expect(button(page, "Confirm add to queue")).toHaveCount(0);
  await expect(button(page, "Add to queue")).toBeDisabled();
  denied = true;
  await button(page, "Refresh review").click();
  await expect(page.getByText("Review requirements")).toHaveCount(0);
  await expect(page.getByText(f.pull.title)).toHaveCount(0);
});

test("a delayed approval submits once, refreshes review and allows an optional manual result", async ({
  page,
}) => {
  const writes: unknown[] = [];
  let release!: () => void;
  const wait = new Promise<void>((resolve) => {
    release = resolve;
  });
  await open(page, tab, {
    [review]: (r) =>
      r.fulfill({
        json: {
          ...s.review,
          can_decide: true,
          checks:
            writes.length === 2
              ? [...s.checks.items.slice(0, 1), { ...s.checks.items[0], id: 12, name: "lint" }]
              : [],
          decisions: writes.length ? s.review.decisions : [],
        },
      }),
    [pull + "/decisions"]: async (r) => {
      writes.push(r.request().postDataJSON());
      await wait;
      await r.fulfill({ json: s.ack });
    },
    [pull + "/checks"]: (r) => {
      writes.push(r.request().postDataJSON());
      return r.fulfill({ json: s.ack });
    },
  });
  const submit = button(page, "Submit decision");
  await submit.press("Enter");
  try {
    await expect(submit).toBeDisabled();
    await page.keyboard.press("Enter");
    await expect(page.getByText("Submitting change…")).toBeVisible();
  } finally {
    release();
  }
  await expect(page.getByText("Approved", { exact: true })).toBeVisible();
  await page.getByLabel("Check name").fill("lint");
  await page.getByLabel("Manual result").selectOption("success");
  await button(page, "Report manual check").click();
  await expect(page.getByText("Manual check recorded.")).toBeVisible();
  await expect(page.getByText("Optional manual checks")).toBeVisible();
  expect(writes).toEqual([
    { ...pin, decision: "approve", body: "", request_id: uuid },
    { ...pin, name: "lint", status: "success", request_id: uuid },
  ]);
});

test("a lost decision retries the original review text and tips after the comparison changes", async ({
  page,
}) => {
  let changed = false;
  const writes: unknown[] = [];
  const revision = { ...f.files.revision, head_oid: "a".repeat(40) };
  await open(page, tab, {
    [review]: (r) => r.fulfill({ json: changed ? { ...s.reviewer, revision } : s.reviewer }),
    [pull + "/files"]: (r) => r.fulfill({ json: changed ? { ...f.files, revision } : f.files }),
    [pull + "/decisions"]: (r) => {
      writes.push(r.request().postDataJSON());
      return writes.length === 1 ? r.abort() : r.fulfill({ json: s.ack });
    },
  });
  await page.getByLabel("Review message").fill("Original revision");
  await button(page, "Submit decision").click();
  await expect(button(page, "Retry decision")).toBeEnabled();
  changed = true;
  await button(page, "Refresh comparison").click();
  await expect(page.getByText(revision.head_oid, { exact: true })).toBeVisible();
  await button(page, "Retry decision").click();
  await expect(page.getByText("Decision recorded.")).toBeVisible();
  expect(writes).toEqual([
    { ...pin, decision: "approve", body: "Original revision", request_id: uuid },
    writes[0],
  ]);
});

test("a lost decision grant alone drops a pending vote, preserving manual check inputs", async ({
  page,
}) => {
  let allowed = true;
  await open(page, tab, {
    [review]: (r) => r.fulfill({ json: { ...s.review, can_decide: allowed } }),
    [pull + "/decisions"]: (r) => r.abort(),
  });
  await page.getByLabel("Check name").fill("package");
  await page.getByLabel("Review message").fill("Remove this draft");
  await button(page, "Submit decision").click();
  await expect(button(page, "Retry decision")).toBeEnabled();
  allowed = false;
  await button(page, "Refresh review").click();
  await expect(button(page, "Retry decision")).toHaveCount(0);
  await expect(button(page, "Report manual check")).toBeEnabled();
  await expect(page.getByLabel("Check name")).toHaveValue("package");
  allowed = true;
  await button(page, "Refresh review").click();
  await expect(page.getByLabel("Review message")).toHaveValue("");
  await expect(page.getByText(/result is uncertain/)).toHaveCount(0);
});

test("retry survives a failed review and the verified summary supersedes a waiting receipt", async ({
  page,
}) => {
  const writes: unknown[] = [];
  let unavailable = false;
  await open(page, tab, {
    [review]: (r) =>
      unavailable
        ? failure(r, 503, "service_unavailable")
        : r.fulfill({ json: writes.length === 2 ? s.missing_source : s.review }),
    [pull + "/queue"]: (r) => {
      writes.push(r.request().postDataJSON());
      unavailable = writes.length === 1;
      return unavailable ? r.abort() : r.fulfill({ json: s.accepted });
    },
    [merges + "/23"]: (r) => r.fulfill({ json: s.waiting }),
  });
  await page.getByLabel("Check name", { exact: true }).fill("Tests");
  await expect(page.getByLabel("Check name", { exact: true })).toHaveJSProperty(
    "willValidate",
    true,
  );
  expect(
    await page
      .getByLabel("Check name", { exact: true })
      .evaluate((el) => (el as HTMLInputElement).validity.patternMismatch),
  ).toBe(true);
  await page.getByLabel("Check name", { exact: true }).fill("");
  await page.getByLabel("Method").selectOption("squash");
  await button(page, "Add to queue").click();
  await button(page, "Confirm add to queue").click();
  await expect(button(page, "Retry add to queue")).toBeEnabled();
  await button(page, "Refresh review").click();
  await expect(page.getByText(/Could not refresh the review/)).toBeVisible();
  await button(page, "Retry add to queue").click();
  await expect(page.getByText("Merge verified")).toBeVisible();
  await expect(page.getByText("Receipt for attempt #23")).toBeVisible();
  await expect(page.getByText("Checking attempt #23")).toHaveCount(0);
  await expect(page.getByText(/Waiting for an operator/)).toHaveCount(0);
  expect(writes).toEqual([writes[0], writes[0]]);
});

test("a later job cannot resurrect the previous cancellation during a failed lookup", async ({
  page,
}) => {
  let current: unknown = s.review;
  let fail = false;
  let release!: () => void;
  const paused = new Promise<void>((resolve) => {
    release = resolve;
  });
  await open(page, tab, {
    [review]: (r) => r.fulfill({ json: current }),
    [pull + "/queue"]: (r) => r.fulfill({ json: s.accepted }),
    [merges + "/23"]: async (r) => {
      if (!fail) return r.fulfill({ json: s.waiting });
      await paused;
      return failure(r, 503, "service_unavailable");
    },
  });
  await page.getByLabel("Method").selectOption("squash");
  await button(page, "Add to queue").click();
  await button(page, "Confirm add to queue").click();
  const text = (status: string) => page.getByText("Attempt #23 · " + status, { exact: true });
  await expect(text("waiting")).toBeVisible();
  current = { ...s.review, attempt: { ...s.waiting, status: "cancelled" } };
  await button(page, "Refresh attempt").click();
  await expect(text("cancelled")).toBeVisible();
  fail = true;
  current = { ...s.review, attempt: { ...s.waiting, id: 24 }, blockers: ["active_attempt"] };
  try {
    await button(page, "Refresh attempt").click();
    await expect(page.getByText("Attempt #24 · waiting")).toBeVisible();
    await expect(text("cancelled")).toBeVisible();
  } finally {
    release();
  }
  await expect(page.getByText(/Status unknown/)).toBeVisible();
  await expect(text("cancelled")).toBeVisible();
  await expect(text("waiting")).toHaveCount(0);
});
