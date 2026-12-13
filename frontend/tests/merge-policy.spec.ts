import { test, expect } from "@playwright/test";
import s from "../../wiki/fixtures/landing.json" with { type: "json" };
import identity from "../../wiki/fixtures/identity.json" with { type: "json" };
import { capture, failure, open, repo, fits } from "./fixtures";

const path = repo + "/merge-policy";
const settings = repo + "/settings";
const uuid = expect.stringMatching(/^[a-f0-9-]{36}$/);
test("owner preserves draft on conflict, retries uncertain save and rereads policy and audit", async ({
  page,
}) => {
  let version = 3;
  let audit = 0;
  const writes: unknown[] = [];
  await open(page, settings, {
    [repo + "/access"]: (r) => r.fulfill({ json: identity.access }),
    [repo + "/audit"]: (r) => {
      audit++;
      return r.fulfill({ json: identity.audit });
    },
    [path]: (r, q) => {
      if (r.request().method() === "GET")
        return r.fulfill({
          json: q.has("branch")
            ? { ...s.policy, version, approvals: version === 3 ? 1 : 2 }
            : s.policies,
        });
      writes.push(r.request().postDataJSON());
      if (writes.length === 1) {
        version = 4;
        return r.fulfill({ status: 409, json: s.policy_changed });
      }
      if (writes.length === 2) return r.abort();
      version = 6;
      return r.fulfill({ json: s.policy_saved });
    },
  });
  await page.getByRole("combobox", { name: "Branch", exact: true }).selectOption("main");
  const approvals = page.getByLabel("Required approvals");
  const checks = page.getByLabel("Required manual checks");
  await expect(approvals).toHaveValue("1");
  await approvals.fill("3");
  await checks.fill("tests,tests");
  const save = page.getByText("Save rule", { exact: true });
  await expect(save).toBeDisabled();
  await checks.fill("tests,lint");
  await page.getByLabel("Require the merge queue").uncheck();
  await save.click();
  await expect(page.getByText(/Version 4/)).toBeVisible();
  await expect(page.getByText(/2 required approvals/)).toBeVisible();
  await expect(approvals).toHaveValue("3");
  await expect(checks).toHaveValue("tests,lint");
  await page.evaluate(() => window.scrollTo(0, 0));
  await capture(page, "policy-conflict");
  await expect(save).toBeDisabled();
  await page.getByText("Apply my draft to version 4").click();
  await save.click();
  await expect(page.getByText(/result is uncertain/)).toBeVisible();
  await expect(save).toBeDisabled();
  await page.getByText("Retry policy change").click();
  await expect(page.getByText(/Version 6/)).toBeVisible();
  await expect(approvals).toHaveValue("2");
  await expect.poll(() => audit).toBe(2);
  const fields = {
    branch: "main",
    protected: "true",
    approvals: "3",
    checks: "tests,lint",
    queue_only: "false",
    request_id: uuid,
  };
  expect(writes).toEqual([{ ...fields, version: "3" }, { ...fields, version: "4" }, writes[1]]);
});

test("a missing protected branch can be removed by name, manual entry works when branch listing fails", async ({
  page,
}) => {
  let unavailable = false,
    removed = false;
  const writes: unknown[] = [];
  await page.setViewportSize({ width: 320, height: 780 });
  await open(page, settings, {
    [repo + "/access"]: (r) => r.fulfill({ json: identity.access }),
    [repo + "/audit"]: (r) => r.fulfill({ json: identity.audit }),
    [repo + "/branches"]: (r) =>
      unavailable ? failure(r, 503, "service_unavailable") : r.fulfill({ json: { items: [] } }),
    [path]: (r, q) => {
      if (r.request().method() === "POST") {
        removed = true;
        writes.push(r.request().postDataJSON());
        return r.fulfill({ json: s.ack });
      }
      if (!q.has("branch")) return r.fulfill({ json: removed ? { items: [] } : s.policies });
      return r.fulfill({
        json: removed
          ? { ...s.unprotected, branch: q.get("branch"), version: 2 }
          : s.policies.items[1],
      });
    },
  });
  await page
    .getByRole("combobox", { name: "Branch", exact: true })
    .selectOption({ label: "retired · protected · missing" });
  const remove = page.getByText("Remove protection", { exact: true });
  await remove.press("Enter");
  await expect(page.getByText("Cancel", { exact: true })).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(remove).toBeFocused();
  await remove.click();
  await page.getByLabel("Confirm branch name").fill("Retired");
  await expect(page.getByText("Confirm removal")).toBeDisabled();
  await capture(page, "policy-missing-320");
  await page.getByLabel("Confirm branch name").fill("retired");
  await page.getByText("Confirm removal").click();
  await expect(page.getByText(/Version 2 · Unprotected/)).toBeVisible();
  expect(writes).toEqual([
    {
      branch: "retired",
      version: "1",
      protected: "false",
      approvals: "0",
      checks: "",
      queue_only: "false",
      request_id: uuid,
    },
  ]);
  unavailable = true;
  await page.getByText("Refresh settings").click();
  await page.getByLabel("Exact branch name").fill("topic/new");
  await page.getByText("Load rule").click();
  await expect(page.getByText(/topic\/new · Version 2/)).toBeVisible();
  await fits(page);
});

test("refreshing settings cannot silently rebase a rule edited in another tab", async ({
  page,
}) => {
  let policy = s.policy;
  const writes: unknown[] = [];
  await open(page, settings, {
    [repo + "/access"]: (r) => r.fulfill({ json: identity.access }),
    [repo + "/audit"]: (r) => r.fulfill({ json: identity.audit }),
    [path]: (r, q) => {
      if (r.request().method() === "POST") writes.push(r.request().postDataJSON());
      return r.fulfill({ json: q.has("branch") ? policy : s.policies });
    },
  });
  await page.getByRole("combobox", { name: "Branch", exact: true }).selectOption("main");
  await page.getByLabel("Required approvals").fill("3");
  policy = { ...policy, version: 4, checks: ["tests", "lint"] };
  await page.getByRole("button", { name: "Refresh settings" }).click();
  await expect(page.getByText("Apply my draft to version 4")).toBeVisible();
  await expect(page.getByText("Save rule", { exact: true })).toBeDisabled();
  await page.getByText("Discard edits", { exact: true }).click();
  await expect(page.getByLabel("Required manual checks")).toHaveValue("tests,lint");
  expect(writes).toEqual([]);
});
