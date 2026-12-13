import { expect, test, type Page, type Route } from "@playwright/test";
import s from "../../docs/fixtures/runs.json" with { type: "json" };
import f from "../../docs/fixtures/responses.json" with { type: "json" };
import landing from "../../docs/fixtures/landing.json" with { type: "json" };
import identity from "../../docs/fixtures/identity.json" with { type: "json" };
import { open, pull, repo, capture, fits, failure } from "./fixtures";

const api = repo + "/automation";
const runs = repo + "/runs";
const list = api + "/runs";
const workflows = api + "/workflows";
const checks = pull + "/runner-checks";
const settings = repo + "/settings";
const tokens = "/account/dispatch-tokens";
const uuid = expect.stringMatching(/^[0-9a-f-]{36}$/);
const mock = (json: unknown) => (r: Route) => r.fulfill({ json });
const button = (p: Page, name: string) => p.getByRole("button", { name, exact: true });
const link = (p: Page, name: string) => p.getByRole("link", { name, exact: true });
const small = { width: 320, height: 780 };
const definitions = { [workflows]: mock(s.workflows), [workflows + "/8"]: mock(s.workflow) };
const general = {
  [repo + "/access"]: mock(identity.access),
  [repo + "/audit"]: mock(identity.audit),
};
const publicRepo = { ...f.repo, visibility: "public" };
const visitor = {
  ...publicRepo,
  role: "visitor",
  can_push: false,
  can_administer: false,
  can_collaborate: false,
};

test("filter exact runs, restore context, and follow literal numbered log links without leaking a query", async ({
  page,
}) => {
  const queries: string[] = [];
  let expired = false;
  await open(page, runs, {
    ...definitions,
    [list]: (r, q) => {
      queries.push(q.toString());
      return r.fulfill({
        json: {
          items: q.has("status")
            ? s.runs.items.filter((i) => i.status === q.get("status"))
            : s.runs.items,
          next: q.has("before") ? null : 52,
        },
      });
    },
    [list + "/51"]: mock(s.run),
    [list + "/51/log"]: (r) =>
      r.fulfill({
        json: expired
          ? s.expired
          : {
              chunks: [
                {
                  step: "unit",
                  text:
                    "hello\n\nA.*\n\u001b[31m<img src=x onerror=alert()>\nnext\n" + "x".repeat(180),
                },
              ],
              expired: false,
              truncated: true,
            },
      }),
  });
  await expect(link(page, "tests #51")).toBeVisible();
  await page.getByLabel("Workflow", { exact: true }).fill("tests");
  await page.getByLabel("Branch ref").fill("fix/http");
  await page.getByRole("combobox", { name: "Status", exact: true }).selectOption("success");
  await page.getByRole("combobox", { name: "Trigger", exact: true }).selectOption("pull");
  await button(page, "Apply filters").press("Enter");
  await link(page, "Older").click();
  await expect
    .poll(() => queries.at(-1))
    .toBe("name=tests&ref=fix%2Fhttp&trigger=pull&status=success&before=52");
  await capture(page, "runs-list");
  await link(page, "tests #51").click();
  await expect(page.getByText(/Output truncated/)).toBeVisible();
  await expect(page.getByText(/\\u001b\[31m<img/)).toBeVisible();
  await expect(page.locator("img")).toHaveCount(0);
  await link(page, "unit line 1").press("Enter");
  await expect(page).toHaveURL(/#step-unit-L1$/);
  await expect(page.locator(".log-row.selected")).toContainText("hello");
  await expect(link(page, "unit line 1")).toBeFocused();
  await page.getByLabel("Search log").fill("a.*");
  await expect(page.getByText("No matches.")).toBeVisible();
  await page.getByLabel("Search log").fill("A.*");
  await page.getByLabel("Context lines").selectOption("1");
  await expect(link(page, "unit line 1")).toHaveCount(0);
  await expect(link(page, "unit line 2")).toBeVisible();
  await link(page, "unit line 3").press("Enter");
  await expect(page).toHaveURL(/before=52#step-unit-L3$/);
  await expect(link(page, "unit line 3")).toBeFocused();
  await expect(page.getByLabel("Search log")).toHaveValue("A.*");
  await capture(page, "runs-detail");
  await page.setViewportSize(small);
  await capture(page, "runs-detail-phone");
  await button(page, "Refresh run").press("Enter");
  await expect(button(page, "Refresh run")).toBeFocused();
  await expect(page.getByLabel("Search log")).toHaveValue("A.*");
  await page.goBack();
  await expect(link(page, "unit line 1")).toBeFocused();
  await page.goForward();
  await expect(link(page, "unit line 3")).toBeFocused();
  await page.reload();
  await expect(link(page, "unit line 3")).toBeFocused();
  expired = true;
  await button(page, "Refresh run").click();
  await expect(page.getByText(/Log expired/)).toBeVisible();
  await expect(page.getByLabel("Search log")).toHaveCount(0);
  await link(page, "Back to runs").click();
  await expect(page.getByLabel("Branch ref")).toHaveValue("fix/http");
  await expect(page.getByRole("combobox", { name: "Trigger", exact: true })).toHaveValue("pull");
  await capture(page, "runs-list-phone");
});

test("manual dispatch confirms the exact branch tip, preserves a lost receipt and rechecks access", async ({
  page,
}) => {
  const writes: unknown[] = [];
  let tip = s.dispatch.oid;
  await open(page, runs + "?name=tests&before=60", {
    ...definitions,
    [list]: mock({ items: [], next: null }),
    [repo + "/branch"]: (r, q) => {
      expect(q.get("name")).toBe("main");
      return r.fulfill({ json: { name: "main", oid: tip } });
    },
    [workflows + "/8/dispatch"]: (r) => {
      writes.push(r.request().postDataJSON());
      tip = "1".repeat(40);
      return writes.length === 1 ? r.abort() : r.fulfill({ json: s.accepted });
    },
  });
  await expect(page.getByText("No older runs.")).toBeVisible();
  await page.getByLabel("Manual workflow").selectOption("8");
  await expect(page.getByText(tip)).toBeVisible();
  await expect(button(page, "Run workflow")).toBeDisabled();
  await page.getByLabel(/Confirm tests/).check();
  await button(page, "Run workflow").click();
  await expect(button(page, "Retry dispatch")).toBeEnabled();
  await button(page, "Refresh access").click();
  await expect(page.getByText(s.dispatch.oid)).toBeVisible();
  await button(page, "Retry dispatch").click();
  await expect(link(page, "View run #51")).toHaveAttribute(
    "href",
    runs + "/51?name=tests&before=60",
  );
  expect(writes).toEqual([{ oid: s.dispatch.oid, request_id: uuid }, writes[0]]);
});

test("rerun and cancellation keep distinct receipts, pending logs and operator recovery", async ({
  page,
}) => {
  const writes: unknown[] = [];
  let status = "waiting";
  await open(page, runs + "/51?name=tests&before=60", {
    ...definitions,
    [list + "/51"]: mock(s.run),
    [list + "/51/log"]: mock(s.log),
    [list + "/51/rerun"]: (r) => {
      writes.push(r.request().postDataJSON());
      return writes.length === 1 ? r.abort() : r.fulfill({ json: { id: 52 } });
    },
    [list + "/52"]: (r) => r.fulfill({ json: { ...s.waiting, status } }),
    [list + "/52/log"]: mock(s.unpublished_log),
    [list + "/52/cancel"]: (r) => {
      writes.push(r.request().postDataJSON());
      status = "cancelling";
      return r.fulfill({ json: s.ack });
    },
  });
  await page.getByLabel("Confirm rerun of attempt #51").check();
  await button(page, "Rerun").click();
  await button(page, "Retry rerun").click();
  await expect(link(page, "View run #52")).toHaveAttribute(
    "href",
    runs + "/52?name=tests&before=60",
  );
  await link(page, "View run #52").click();
  await expect(link(page, "Back to runs")).toHaveAttribute("href", runs + "?name=tests&before=60");
  await expect(page.getByText(/Log pending/)).toBeVisible();
  await expect(link(page, "Previous attempt #51")).toBeVisible();
  await page.getByLabel("Confirm cancel of attempt #52").check();
  await button(page, "Cancel run").click();
  await expect(page.getByText(/Cancellation pending/)).toBeVisible();
  status = "recovery_required";
  await button(page, "Refresh run").click();
  await expect(page.getByText(/Ask the operator/)).toBeVisible();
  await expect(button(page, "Cancel run")).toHaveCount(0);
  await expect(button(page, "Rerun")).toHaveCount(0);
  expect(writes).toEqual([{ request_id: uuid }, writes[0], { request_id: uuid }]);
  expect(writes[0]).not.toEqual(writes[2]);
});

test("runner-only blockers, a stale generation, and a PR dispatch tied to both commits", async ({
  page,
}) => {
  let generation = 1;
  const writes: unknown[] = [];
  await open(page, pull + "?tab=merge", {
    ...definitions,
    [pull + "/review"]: mock({ ...landing.review, blockers: ["checks_required"] }),
    [checks]: (r) => r.fulfill({ json: { ...s.runner_checks, generation } }),
    [pull + "/runs"]: (r) => {
      writes.push(r.request().postDataJSON());
      return r.fulfill({ json: { id: 53 } });
    },
  });
  await expect(page.getByText(/different revisions/)).toBeVisible();
  await expect(link(page, "Run #52")).toHaveCount(0);
  await expect(page.locator(".review-status")).toContainText("checks required");
  await expect(page.getByText(/All required checks must pass/)).toBeVisible();
  generation = 2;
  await button(page, "Refresh review").click();
  await expect(link(page, "Run #52")).toHaveAttribute("href", runs + "/52");
  await page.getByLabel("Pull workflow").selectOption("8");
  await page.getByLabel(/Confirm tests/).check();
  await page.evaluate(() => window.scrollTo(0, 0));
  await capture(page, "runner-merge");
  await page.setViewportSize(small);
  await page.evaluate(() => window.scrollTo(0, 0));
  await capture(page, "runner-merge-phone");
  await button(page, "Run workflow").click();
  await expect(link(page, "View run #53")).toBeVisible();
  expect(writes).toEqual([{ ...s.pull_dispatch, request_id: uuid }]);
});

test("a log denial removes private content before a slow public membership refresh finishes", async ({
  page,
}) => {
  let denied = false;
  let resume!: () => void;
  const gate = new Promise<void>((r) => (resume = r));
  await open(page, runs + "/51", {
    ...definitions,
    [repo]: async (r) => {
      if (denied) await gate;
      await r.fulfill({ json: denied ? visitor : publicRepo });
    },
    [list + "/51"]: mock(s.run),
    [list + "/51/log"]: (r) => {
      if (denied) return failure(r, 403, "forbidden");
      return r.fulfill({ json: s.log });
    },
  });
  await expect(page.getByText("Checking HTTP")).toBeVisible();
  denied = true;
  try {
    await button(page, "Refresh run").click();
    await expect(page.getByText(/Only repository members/)).toBeVisible();
    await expect(page.locator("body")).not.toContainText("Checking HTTP");
    await expect(page.locator("body")).not.toContainText("tests #51");
  } finally {
    resume();
  }
  await expect(link(page, "Runs")).toHaveCount(0);
});
test("guests and signed-in visitors never request workflow or runner data", async ({ page }) => {
  let signedIn = false;
  let reads = 0;
  const privateRead = (r: Route) => {
    reads++;
    return failure(r, 403, "forbidden");
  };
  await open(page, pull + "?tab=merge", {
    "/session": (r) => r.fulfill({ json: signedIn ? f.session : f.logout }),
    [repo]: mock(visitor),
    [pull + "/review"]: mock({ ...landing.review, blockers: ["checks_required"] }),
    [checks]: privateRead,
    [workflows]: privateRead,
    [list]: privateRead,
  });
  for (const signed of [false, true]) {
    signedIn = signed;
    await page.goto(pull + "?tab=merge");
    await expect(page.getByText(/All required checks must pass/)).toBeVisible();
    await expect(link(page, "Runs")).toHaveCount(0);
    await page.goto(runs);
    await expect(page.getByText(/Only repository members/)).toBeVisible();
  }
  expect(reads).toBe(0);
});

test("owner validates, reviews pinned reuse, guards Back and retries the exact publication", async ({
  page,
}) => {
  const raw = JSON.stringify(
    { ...s.caller.definition, steps: [{ name: "lint", argv: ["/usr/bin/true"], seconds: 2 }] },
    null,
    2,
  );
  const writes: Record<string, string>[] = [];
  let published = false;
  const versions = [s.reusable, s.workflow];
  const expanded = [{ name: "lint", argv: ["/usr/bin/true"], seconds: 2 }, ...s.validated.expanded];
  await open(page, settings, {
    ...general,
    [workflows]: (r) => {
      if (r.request().method() === "GET")
        return r.fulfill({ json: { items: published ? [...versions, s.caller] : versions } });
      writes.push(r.request().postDataJSON());
      published = true;
      return writes.length === 1 ? r.abort() : r.fulfill({ json: { id: 9 } });
    },
    [workflows + "/validate"]: (r) => {
      expect(r.request().postDataJSON()).toEqual({
        name: "ci",
        version: "0",
        definition: JSON.stringify(
          { ...JSON.parse(raw), steps: [...JSON.parse(raw).steps, { uses: 6 }] },
          null,
          2,
        ),
      });
      return r.fulfill({ json: { expanded } });
    },
    [workflows + "/9/history"]: mock({ items: [s.caller], next: null }),
  });
  await link(page, "Automation").click();
  await page.getByLabel("Workflow name").fill("ci");
  const json = page.getByLabel("Definition (JSON)");
  await json.fill(raw);
  await page.getByLabel("Reusable revision").selectOption("6");
  await button(page, "Append step").click();
  await page.goBack();
  await button(page, "Stay").press("Enter");
  await expect(json).toHaveValue(/"uses": 6/);
  await button(page, "Validate workflow").click();
  await expect(page.getByText("Expanded commands · 32 seconds maximum")).toBeVisible();
  await expect(
    page
      .locator(".notice")
      .getByText(JSON.stringify(s.workflow.expanded[0]!.argv), { exact: true }),
  ).toBeVisible();
  await capture(page, "automation-preview");
  await page.setViewportSize(small);
  await capture(page, "automation-preview-phone");
  const value = await json.inputValue();
  await button(page, "Publish workflow").click();
  await expect(json).toBeDisabled();
  await link(page, "General").click();
  await button(page, "Stay").click();
  await button(page, "Retry publication").click();
  await expect(page.getByText(/Published ci/)).toBeVisible();
  expect(writes).toEqual([
    { name: "ci", version: "0", definition: value, request_id: uuid },
    writes[0],
  ]);
  await button(page, "Version history · ci").click();
  await expect(page.getByRole("region", { name: "ci history" })).toContainText("ci v1");
  await fits(page);
});

test("shared policy conflict retains edits and protection removal leads to Automation", async ({
  page,
}) => {
  let version = 4;
  let cleared = false;
  const writes: unknown[] = [];
  await open(page, settings, {
    ...general,
    ...definitions,
    [repo + "/merge-policy"]: (r, q) =>
      r.request().method() === "POST"
        ? r.fulfill({ status: 409, json: s.requirements_present })
        : r.fulfill({ json: q.has("branch") ? { ...landing.policy, version } : landing.policies }),
    [api + "/requirements"]: (r, q) => {
      if (r.request().method() === "GET") {
        expect(q.get("branch")).toBe("main");
        return r.fulfill({
          json: { branch: "main", version, workflows: cleared ? [] : ["tests"] },
        });
      }
      writes.push(r.request().postDataJSON());
      version++;
      if (writes.length === 1) return r.fulfill({ status: 409, json: s.policy_changed });
      if (writes.length === 2) return r.abort();
      cleared = true;
      return r.fulfill({ json: s.ack });
    },
  });
  await page.getByRole("combobox", { name: "Branch", exact: true }).selectOption("main");
  await page.getByLabel("Required approvals").fill("4");
  await link(page, "Automation").click();
  await button(page, "Stay").click();
  await button(page, "Discard edits").click();
  await button(page, "Remove protection").click();
  await page.getByLabel("Confirm branch name").fill("main");
  await button(page, "Confirm removal").click();
  await link(page, "Clear runner requirements in Automation").click();
  const check = page.getByLabel("tests", { exact: true });
  await expect(check).toBeChecked();
  await check.uncheck();
  await button(page, "Save requirements").click();
  await expect(button(page, "Apply my draft to version 5")).toBeVisible();
  await expect(check).not.toBeChecked();
  await button(page, "Apply my draft to version 5").click();
  await button(page, "Save requirements").click();
  await button(page, "Retry requirements").click();
  await expect(page.getByText(/Policy version 7/)).toBeVisible();
  expect(writes).toEqual([
    { branch: "main", version: "4", workflows: "", request_id: uuid },
    { branch: "main", version: "5", workflows: "", request_id: uuid },
    writes[1],
  ]);
  await link(page, "General").click();
  await page.getByRole("combobox", { name: "Branch", exact: true }).selectOption("main");
  await expect(page.getByText(/Version 7 · Protected/)).toBeVisible();
});

test("dispatch credentials keep independent cursors, one-time values and a lost issuance through history", async ({
  page,
}) => {
  let count = 0;
  let issuer = "";
  let revoked = false;
  const secret = "fixture-private";
  await open(page, "/account?before=2&packageBefore=4&dispatchBefore=5&tokens=repository", {
    "/account/tokens": mock(identity.tokens),
    "/repos": mock({ items: [f.repo, { ...f.repo, id: 9, can_administer: false }] }),
    [workflows]: mock({
      items: [s.workflow, s.blocked_caller, s.reusable, { ...s.workflow, id: 10, enabled: false }],
    }),
    [tokens]: (r, q) => {
      if (r.request().method() === "GET")
        return r.fulfill({
          json: q.has("before")
            ? {
                items: revoked
                  ? []
                  : [
                      {
                        ...s.dispatch_tokens.items[0],
                        issuance_id: issuer || s.created_dispatch_token.issuance_id,
                      },
                    ],
                next: null,
              }
            : { items: [], next: 5 },
        });
      const data = r.request().postDataJSON();
      expect(data).toEqual({ repo_id: "7", workflow_id: "8", issuance_id: uuid, password: secret });
      issuer = data.issuance_id;
      if (++count === 1)
        return r.fulfill({ status: 403, json: { code: "invalid_password", detail: secret } });
      if (count === 2)
        return r.fulfill({ json: { ...s.created_dispatch_token, issuance_id: issuer } });
      return r.abort();
    },
    [tokens + "/3/revoke"]: (r) => {
      expect(r.request().postDataJSON()).toEqual({ password: secret });
      revoked = true;
      return r.fulfill({ json: s.ack });
    },
  });
  await expect(button(page, "Repository tokens")).toHaveAttribute("aria-pressed", "true");
  await button(page, "Dispatch tokens").click();
  const repository = page.getByLabel("Repository", { exact: true });
  const pick = page.getByLabel("Workflow revision", { exact: true });
  await expect(repository.locator("option")).toHaveCount(2);
  await repository.selectOption("7");
  await pick.selectOption("8");
  await expect(pick.locator("option")).toHaveCount(2);
  await expect(page.getByRole("article")).toContainText("Repository #7 · Workflow revision #8");
  await capture(page, "dispatch-account");
  await page.setViewportSize(small);
  await capture(page, "dispatch-account-phone");
  const password = page.getByLabel("Current password", { exact: true });
  const submit = button(page, "Create dispatch token");
  await password.fill(secret);
  await submit.click();
  await expect(page.getByText(/Check your current password/)).toBeVisible();
  await expect(page.locator("body")).not.toContainText(secret);
  await password.fill(secret);
  await submit.click();
  await expect(page.getByText(s.created_dispatch_token.token)).toBeVisible();
  await page.goBack();
  await expect(page.getByText(s.created_dispatch_token.token)).toBeVisible();
  await page.goForward();
  await button(page, "I’ve saved it").click();
  await pick.selectOption("8");
  await password.fill(secret);
  await submit.click();
  await expect(page.getByText(/Token creation is unconfirmed/)).toBeVisible();
  await page.goBack();
  await expect(page.getByRole("alert")).toContainText(issuer);
  await link(page, "Newest").click();
  await expect(page).toHaveURL("/account?before=2&packageBefore=4&tokens=dispatch");
  await link(page, "Older").click();
  await expect(page.getByText(/Matching issuance/)).toBeVisible();
  await button(page, "Revoke dispatch token #3").click();
  await password.fill(secret);
  await button(page, "Confirm revocation").click();
  await expect(page.getByText("Dispatch token #3 revoked.")).toBeVisible();
  expect(count).toBe(3);
});

test("legacy automation 404 leaves manual reporting, settings, token lists and repository data usable", async ({
  page,
}) => {
  const absent = (r: Route) => failure(r, 404, "not_found");
  await open(page, runs, {
    ...general,
    [workflows]: absent,
    [list]: absent,
    [checks]: absent,
    [tokens]: absent,
    "/account/tokens": mock(identity.tokens),
  });
  await expect(page.getByText(/Automation is unavailable/)).toBeVisible();
  await link(page, "Manage workflows").click();
  await expect(page.getByText(/General settings remain available/)).toBeVisible();
  await link(page, "General").click();
  await expect(page.getByText("Branch protection")).toBeVisible();
  await page.goto(pull + "?tab=merge");
  await expect(page.getByText(/Runner checks are unavailable/)).toBeVisible();
  await expect(button(page, "Report manual check")).toBeEnabled();
  await page.goto("/account?dispatchBefore=3&packageBefore=5");
  await expect(page.getByText(/Dispatch tokens are unavailable/)).toBeVisible();
  await button(page, "Repository tokens").click();
  await expect(page.getByText("#1 · account")).toBeVisible();
});

test("a stale validation keeps raw edits and disabling a dependency replays against the original revision", async ({
  page,
}) => {
  const writes: unknown[] = [];
  let version = 2;
  let disabled = false;
  await open(page, settings + "?tab=automation", {
    [workflows]: (r) =>
      r.fulfill({
        json: {
          items: [
            { ...s.workflow, version, id: version + 6 },
            disabled ? { ...s.reusable, id: 12, version: 2, enabled: false } : s.reusable,
            disabled ? s.blocked_caller : s.caller,
          ],
        },
      }),
    [workflows + "/validate"]: (r) => {
      version = 3;
      return r.fulfill({ status: 409, json: s.workflow_changed });
    },
    [workflows + "/6/disable"]: (r) => {
      writes.push(r.request().postDataJSON());
      disabled = true;
      return writes.length === 1 ? r.abort() : r.fulfill({ json: { id: 12 } });
    },
  });
  const editor = page.getByLabel("Workflow to edit");
  await editor.selectOption("tests");
  const raw = s.publish.definition + "  ";
  await page.getByLabel("Definition (JSON)").fill(raw);
  await button(page, "Validate workflow").click();
  await button(page, "Apply draft to version 3").click();
  await expect(page.getByLabel("Definition (JSON)")).toHaveValue(raw);
  await expect(button(page, "Publish workflow")).toHaveCount(0);
  await button(page, "Discard edits").click();
  await editor.selectOption("unit");
  await page.getByLabel(/Disable unit v1/).check();
  await button(page, "Disable workflow").click();
  await expect(button(page, "Retry disable")).toBeVisible();
  await button(page, "Refresh automation").click();
  await expect(page.getByText("ci v1 · #9 · Disabled or blocked")).toBeVisible();
  await button(page, "Retry disable").click();
  await expect(page.getByText("Disabled unit · Revision #12.")).toBeVisible();
  expect(writes).toEqual([{ request_id: uuid }, writes[0]]);
});
test("a PR reader loses private results on downgrade, with manual checks still available", async ({
  page,
}) => {
  let member = true;
  await open(page, pull + "?tab=merge", {
    [repo]: (r) =>
      r.fulfill({
        json: member
          ? { ...publicRepo, role: "reader", can_push: false, can_administer: false }
          : visitor,
      }),
    [checks]: (r) => (member ? r.fulfill({ json: s.runner_checks }) : failure(r, 403, "forbidden")),
  });
  await expect(link(page, "Run #52")).toBeVisible();
  await expect(page.getByLabel("Pull workflow")).toHaveCount(0);
  member = false;
  await button(page, "Refresh review").click();
  await expect(link(page, "Run #52")).toHaveCount(0);
  await expect(link(page, "Runs")).toHaveCount(0);
  await expect(page.getByText("Required manual checks")).toBeVisible();
});
test("direct links reach later log pages and changing step preserves original numbers", async ({
  page,
}) => {
  await page.setViewportSize(small);
  await page.emulateMedia({ reducedMotion: "reduce" });
  await open(page, runs + "/51#step-unit-L255", {
    ...definitions,
    [list + "/51"]: mock({
      ...s.run,
      steps: [...s.run.steps, { ...s.run.steps[0], name: "lint" }],
    }),
    [list + "/51/log"]: mock({
      ...s.log,
      chunks: [
        { step: "unit", text: "\n".repeat(254) + "target\n" },
        { step: "lint", text: "target" },
      ],
    }),
  });
  await expect(link(page, "unit line 255")).toBeFocused();
  await page.getByLabel("Search log").fill("target");
  await page.getByRole("combobox", { name: "Step", exact: true }).selectOption("lint");
  await expect(link(page, "lint line 1")).toBeVisible();
  await expect(link(page, "unit line 255")).toHaveCount(0);
  await button(page, "Clear search").click();
  await button(page, "Next lines").click();
  await expect(link(page, "unit line 255")).toBeVisible();
  await page.getByRole("combobox", { name: "Step", exact: true }).selectOption("unit");
  await expect(link(page, "lint line 1")).toHaveCount(0);
  await page.evaluate(() => {
    location.hash = "#step-lint-L1";
  });
  await expect(link(page, "lint line 1")).toBeFocused();
  await fits(page);
});
test("General protects other edits across tab navigation and publication never bypasses server validation", async ({
  page,
}) => {
  await open(page, settings, {
    ...general,
    ...definitions,
    [workflows + "/validate"]: (r) => failure(r, 413, "limit_exceeded"),
  });
  const name = page.getByLabel("New repository name");
  await name.fill("unsaved");
  await link(page, "Automation").click();
  await button(page, "Stay").click();
  await expect(name).toHaveValue("unsaved");
  await name.fill(f.repo.name);
  await link(page, "Automation").click();
  await page.getByLabel("Workflow name").fill("limits");
  const field = page.getByLabel("Definition (JSON)");
  await field.fill(s.publish.definition + " ".repeat(16384));
  await expect(button(page, "Validate workflow")).toBeDisabled();
  await field.fill(s.publish.definition);
  await button(page, "Validate workflow").click();
  await expect(page.getByRole("alert")).toContainText("limit_exceeded");
  await expect(field).toHaveValue(s.publish.definition);
  await expect(button(page, "Publish workflow")).toHaveCount(0);
});

test("write denial restores reads after confirmation of a reader role", async ({ page }) => {
  let reader = false;
  await open(page, runs + "/52", {
    ...definitions,
    [repo]: (r) =>
      r.fulfill({
        json: reader
          ? { ...publicRepo, role: "reader", can_push: false, can_administer: false }
          : publicRepo,
      }),
    [list + "/52"]: mock(s.waiting),
    [list + "/52/log"]: mock(s.unpublished_log),
    [list + "/52/cancel"]: (r) => {
      reader = true;
      return failure(r, 403, "forbidden");
    },
  });
  await page.getByLabel("Confirm cancel of attempt #52").check();
  await button(page, "Cancel run").click();
  await expect(page.getByText("reader", { exact: true })).toBeVisible();
  await expect(button(page, "Cancel run")).toHaveCount(0);
  await expect(page.getByText(/Log pending/)).toBeVisible();
  await expect(page.getByRole("heading", { name: "tests #52" })).toBeVisible();
});

test("read terminal logs after a pending log response races completion", async ({ page }) => {
  let finish = false;
  let sent!: () => void;
  const pendingRead = new Promise<void>((resolve) => (sent = resolve));
  let terminal = false;
  await open(page, runs + "/52", {
    ...definitions,
    [list + "/52"]: async (r) => {
      if (!finish) return r.fulfill({ json: s.waiting });
      await pendingRead;
      terminal = true;
      return r.fulfill({ json: { ...s.run, id: 52 } });
    },
    [list + "/52/log"]: async (r) => {
      if (terminal) return r.fulfill({ json: s.log });
      await r.fulfill({ json: s.unpublished_log });
      if (finish) sent();
    },
  });
  await expect(page.getByText(/Log pending/)).toBeVisible();
  finish = true;
  await button(page, "Refresh run").click();
  await expect(page.getByText("Checking HTTP")).toBeVisible();
});
