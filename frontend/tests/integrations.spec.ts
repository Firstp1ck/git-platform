import { expect, test, type Page, type Route } from "@playwright/test";
import s from "../../wiki/fixtures/integrations.json" with { type: "json" };
import f from "../../wiki/fixtures/responses.json" with { type: "json" };
import identity from "../../wiki/fixtures/identity.json" with { type: "json" };
import { open, pull, repo, capture, fits, failure } from "./fixtures";

const settings = repo + "/settings?tab=integrations";
const api = repo + "/integrations";
const hooks = api + "/hooks";
const deliveries = api + "/deliveries";
const policy = api + "/contribution-policy";
const proposals = api + "/contributions";
const list = repo + "/contributions";
const mock = (json: unknown) => (r: Route) => r.fulfill({ json });
const button = (p: Page, name: string) => p.getByRole("button", { name, exact: true });
const link = (p: Page, name: string) => p.getByRole("link", { name, exact: true });
const small = { width: 320, height: 780 };
const uuid = expect.stringMatching(/^[0-9a-f-]{36}$/);
const admin = {
  [api + "/extensions"]: (r: Route) => failure(r, 404, "not_found"),
  [hooks]: mock(s.hooks),
  [policy]: mock(s.policy),
  [deliveries]: mock(s.deliveries),
};
const writer = { ...f.repo, owner: "river", role: "writer", can_administer: false };
const visitor = {
  ...writer,
  visibility: "public",
  role: "visitor",
  can_push: false,
  can_collaborate: false,
};
const empty = { ...s.hooks, items: [] };

test("owner confirms the exact new destination, preserves an interrupted receipt and removes an inactive subscription", async ({
  page,
}) => {
  const changes: Record<string, string>[] = [];
  let saved = false;
  let revision = "a".repeat(64);
  let unavailable = false;
  await open(page, settings, {
    ...admin,
    [hooks]: (r) => {
      if (r.request().method() === "GET")
        return r.fulfill({
          json: saved
            ? unavailable
              ? s.invalid
              : s.overflow
            : { ...empty, destinations: [{ ...s.hooks.destinations[0], revision }] },
        });
      changes.push(r.request().postDataJSON());
      if (changes.length === 1) {
        revision = "b".repeat(64);
        return failure(r, 409, "destination_changed");
      }
      saved = true;
      return changes.length === 2 ? r.abort() : r.fulfill({ json: s.subscribed });
    },
    [hooks + "/3/remove"]: (r) => {
      changes.push(r.request().postDataJSON());
      saved = false;
      return r.fulfill({ json: s.ack });
    },
  });
  await page.getByLabel("Destination").selectOption("builds");
  await page.getByLabel("pull.merged").check();
  await page.getByLabel("issue.opened").press("Space");
  await expect(button(page, "Subscribe")).toBeDisabled();
  await page.getByLabel("Confirm private event sharing").check();
  await capture(page, "integration-subscribe");
  await button(page, "Subscribe").press("Enter");
  await expect(page.getByText(/Rejected destination_changed/)).toBeVisible();
  await expect(button(page, "Subscribe")).toBeDisabled();
  await page.getByLabel("Confirm private event sharing").check();
  await button(page, "Subscribe").click();
  await expect(page.getByText(/result is uncertain/)).toBeVisible();
  await link(page, "General").click();
  await button(page, "Stay").click();
  await button(page, "Refresh integrations").click();
  await button(page, "Retry subscription").click();
  await expect(page.getByText(/4 missed events/)).toBeVisible();
  expect(changes[0]).toEqual({ ...s.subscribe, request_id: uuid });
  expect(changes[1]).toEqual({ ...s.subscribe, revision, request_id: uuid });
  expect(changes[1]!.request_id).not.toBe(changes[0]!.request_id);
  expect(changes[2]).toEqual(changes[1]);
  unavailable = true;
  await button(page, "Refresh integrations").click();
  await expect(page.getByText(/configuration is invalid/)).toBeVisible();
  await button(page, "Remove builds").click();
  await expect(button(page, "Cancel")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(button(page, "Remove builds")).toBeFocused();
  await button(page, "Remove builds").click();
  await button(page, "Confirm removal").click();
  await expect(page.getByText("No subscriptions yet.")).toBeVisible();
  expect(changes[3]).toEqual({ request_id: uuid });
});

test("delivery pages preserve filters and keyboard focus, replay the pinned attempt and refresh terminal history", async ({
  page,
}) => {
  const requests: unknown[] = [];
  let query = "";
  await page.addInitScript(() => {
    Date.now = () => Date.parse("2026-12-12T19:00:15Z");
  });
  await page.setViewportSize(small);
  await page.emulateMedia({ reducedMotion: "reduce" });
  await open(page, settings, {
    ...admin,
    [deliveries]: (r, q) => {
      query = q.toString();
      return r.fulfill({ json: { ...s.deliveries, next: q.has("before") ? null : 29 } });
    },
    [deliveries + "/26"]: (r) =>
      r.fulfill({ json: requests.length >= 2 ? s.delivered : s.delivery }),
    [deliveries + "/26/retry"]: (r) => {
      requests.push(r.request().postDataJSON());
      return requests.length === 1 ? r.abort() : r.fulfill({ json: s.ack });
    },
  });
  await page.getByLabel("Subscription ID").fill("3");
  await page.getByLabel("Delivery status").selectOption("waiting");
  await button(page, "Filter deliveries").press("Enter");
  await link(page, "Older").click();
  await expect.poll(() => query).toBe("hook=3&status=waiting&before=29");
  const url = page.url();
  await link(page, "Delivery #26 · issue.opened").press("Enter");
  const heading = page.getByRole("heading", { name: "Delivery #26" });
  await expect(heading).toBeFocused();
  await expect(page.getByRole("heading", { name: "Event subscriptions" })).toBeHidden();
  await expect(button(page, "Retry delivery now")).toBeDisabled();
  await capture(page, "integration-delivery-phone");
  await page.goBack();
  await expect(page).toHaveURL(url);
  await expect(page.getByRole("heading", { name: "Delivery history" })).toBeFocused();
  await page.goForward();
  await expect(heading).toBeFocused();
  await page.getByLabel(/duplicate processing/).press("Space");
  await button(page, "Retry delivery now").press("Enter");
  await button(page, "Retry original request").click();
  await expect(page.getByText(/HTTP 204/)).toBeVisible();
  await expect(button(page, "Retry delivery now")).toHaveCount(0);
  expect(requests[0]).toEqual({ ...s.retry, request_id: uuid });
  expect(requests[1]).toEqual(requests[0]);
  await link(page, "Back to deliveries").click();
  await expect(page).toHaveURL(url);
  await expect(page.getByLabel("Subscription ID")).toHaveValue("3");
  await fits(page);
});

test("policy edits recover from a stale version, and settings disappear on confirmed access loss", async ({
  page,
}) => {
  const requests: Record<string, string>[] = [];
  let owner = true;
  await open(page, settings, {
    ...admin,
    [repo]: (r) => r.fulfill({ json: owner ? f.repo : writer }),
    [hooks]: mock(s.absent),
    [policy]: (r) => {
      if (r.request().method() === "GET")
        return r.fulfill({
          json: {
            ...s.policy,
            version: requests.length,
            mode: ["hold", "decline", "allow"][requests.length],
          },
        });
      requests.push(r.request().postDataJSON());
      return requests.length === 1 ? failure(r, 409, "policy_changed") : r.fulfill({ json: s.ack });
    },
  });
  await expect(page.getByText(/No destinations are configured/)).toBeVisible();
  await page.getByLabel("Automated contributions").selectOption("allow");
  await link(page, "Automation").click();
  await button(page, "Stay").click();
  await button(page, "Save policy").click();
  await expect(page.getByText(/Current policy.*Version 1/)).toBeVisible();
  await button(page, "Save policy").click();
  await expect(page.getByText(/Current policy.*Version 2/)).toBeVisible();
  expect(requests[0]).toEqual({ ...s.set_policy, request_id: uuid });
  expect(requests[1]).toEqual({ ...s.set_policy, request_id: uuid, version: "1" });
  expect(requests[1]!.request_id).not.toBe(requests[0]!.request_id);
  owner = false;
  await button(page, "Refresh integrations").click();
  await expect(page.getByText(/Only the owner/)).toBeVisible();
  await expect(page.getByText(/builds.example.org/)).toHaveCount(0);
});

async function declare(page: Page, draft: typeof s.issue | typeof s.pending) {
  await page.getByLabel("Title").fill(draft.title);
  await page.getByLabel("Description").fill(draft.body);
  await page.getByLabel("Declare an automated contribution").press("Space");
  await page.getByLabel("Tool name").fill(draft.tool);
}
test("a declined issue keeps the draft, rechecks visibility and policy, and replays an interrupted submission", async ({
  page,
}) => {
  const requests: Record<string, string>[] = [];
  let decline = false;
  let visibility = 2;
  await page.setViewportSize(small);
  await open(page, repo + "/issues", {
    [policy]: (r) =>
      r.fulfill({
        json: { ...s.policy, mode: decline ? "decline" : "hold", visibility_version: visibility },
      }),
    [proposals]: (r) => {
      requests.push(r.request().postDataJSON());
      if (requests.length === 1) {
        decline = true;
        return failure(r, 403, "automation_declined");
      }
      if (requests.length === 2) {
        visibility++;
        return failure(r, 409, "visibility_changed");
      }
      if (requests.length === 3) return r.abort();
      if (requests.length === 4) return failure(r, 403, "csrf_failed");
      return r.fulfill({ json: { id: 28 } });
    },
    [proposals + "/28"]: mock(s.issue),
  });
  await expect(link(page, "Declared contributions")).toHaveAttribute("href", list);
  await link(page, "New issue").click();
  await declare(page, s.issue);
  const confirm = page.getByLabel("Confirm private submission");
  const submit = button(page, "Submit contribution");
  await confirm.check();
  await submit.click();
  await expect(page.getByText(/This repository declines/)).toBeVisible();
  await expect(page.getByLabel("Description")).toHaveValue(s.issue.body);
  await expect(submit).toBeDisabled();
  decline = false;
  await button(page, "Refresh preview").click();
  await confirm.press("Space");
  await submit.press("Enter");
  await expect(page.getByText(/Rejected visibility_changed/)).toBeVisible();
  await expect(confirm).not.toBeChecked();
  await confirm.check();
  await submit.click();
  await expect(page.getByLabel("Title")).not.toBeEditable();
  await expect(page.getByLabel("Declare an automated contribution")).toBeDisabled();
  await button(page, "Retry original submission").click();
  await expect(page.getByText(/Rejected csrf_failed/)).toBeVisible();
  await capture(page, "integration-receipt-phone");
  await button(page, "Retry original submission").click();
  await expect(page).toHaveURL(list + "/28");
  await expect(page.getByText(s.issue.body)).toBeVisible();
  expect(requests[0]).toEqual({ ...s.issue_submit, request_id: uuid });
  expect(requests[2]).toEqual({ ...s.issue_submit, visibility_version: "3", request_id: uuid });
  expect(new Set(requests.slice(0, 3).map((v) => v.request_id)).size).toBe(3);
  expect(requests.slice(3)).toEqual([requests[2], requests[2]]);
});

test("pull declarations refresh exact tips, require renewed consent and resolve the receipt to the published work", async ({
  page,
}) => {
  const requests: Record<string, string>[] = [];
  const names: string[] = [];
  const moved = "9".repeat(40);
  await open(page, repo + "/pulls", {
    [policy]: mock({ ...s.policy, mode: "allow" }),
    [repo + "/branches"]: mock({
      items: [
        { name: "main", oid: "1".repeat(40) },
        { name: "format", oid: "2".repeat(40) },
      ],
    }),
    [repo + "/branch"]: (r, q) => {
      const name = q.get("name")!;
      names.push(name);
      return r.fulfill({
        json: {
          name,
          oid: name === "main" ? s.pending.base_oid : requests.length ? moved : s.pending.head_oid,
        },
      });
    },
    [proposals]: (r) => {
      requests.push(r.request().postDataJSON());
      return requests.length === 1
        ? failure(r, 409, "revision_changed")
        : r.fulfill({ json: s.submitted });
    },
    [proposals + "/27"]: mock({ ...s.accepted, head_oid: moved }),
  });
  await expect(link(page, "Declared contributions")).toHaveAttribute("href", list);
  await link(page, "New pull request").click();
  await declare(page, s.pending);
  await expect(page.getByText(s.pending.head_oid)).toBeVisible();
  await page.getByLabel("Confirm private submission").check();
  await capture(page, "integration-pull");
  await button(page, "Submit contribution").click();
  await expect(page.getByText(moved)).toBeVisible();
  await expect(button(page, "Submit contribution")).toBeDisabled();
  await page.getByLabel("Confirm private submission").check();
  await button(page, "Submit contribution").click();
  await expect(link(page, "View pull request #43")).toHaveAttribute("href", repo + "/pulls/43");
  expect(names.sort()).toEqual(["format", "format", "main", "main"]);
  expect(requests[0]).toEqual({ ...s.submit, request_id: uuid });
  expect(requests[1]).toEqual({ ...s.submit, head_oid: moved, request_id: uuid });
  expect(requests[1]!.request_id).not.toBe(requests[0]!.request_id);
});

test("owner filters pending work and rejects a stale proposal after publication fails", async ({
  page,
}) => {
  let query = "";
  const requests: Record<string, string>[] = [];
  await page.setViewportSize(small);
  await open(page, list, {
    [proposals]: (r, q) => {
      query = q.toString();
      return r.fulfill({ json: { ...s.contributions, next: q.has("before") ? null : 31 } });
    },
    [proposals + "/27"]: (r) => r.fulfill({ json: requests.length >= 2 ? s.rejected : s.pending }),
    [proposals + "/27/decide"]: (r) => {
      requests.push(r.request().postDataJSON());
      return requests.length === 1
        ? failure(r, 409, "contribution_stale")
        : r.fulfill({ json: s.ack });
    },
  });
  await link(page, "Pending").click();
  await link(page, "Older").click();
  await expect.poll(() => query).toBe("state=pending&before=31");
  const url = page.url();
  await capture(page, "integration-list-phone");
  await link(page, "#27 " + s.pending.title).press("Enter");
  await button(page, "Publish pull request").click();
  await expect(button(page, "Cancel")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(button(page, "Publish pull request")).toBeFocused();
  await button(page, "Publish pull request").click();
  await button(page, "Confirm publication").click();
  await expect(button(page, "Publish pull request")).toBeDisabled();
  await capture(page, "integration-decision-phone");
  await button(page, "Reject contribution").click();
  await button(page, "Confirm rejection").click();
  await expect(page.getByText("rejected", { exact: true })).toBeVisible();
  await link(page, "Back to contributions").click();
  await expect(page).toHaveURL(url);
  expect(requests[0]).toEqual({ decision: "accept", request_id: uuid });
  expect(requests[1]).toEqual({ decision: "reject", request_id: uuid });
});
test("a sponsor can withdraw but cannot publish, and a denied refresh clears private pins", async ({
  page,
}) => {
  let rejected = false;
  let denied = false;
  await open(page, list + "/27", {
    [repo]: mock(writer),
    [proposals + "/27"]: (r) =>
      denied
        ? failure(r, 403, "forbidden")
        : r.fulfill({ json: { ...(rejected ? s.rejected : s.pending), sponsor: "lab" } }),
    [proposals + "/27/decide"]: (r) => {
      expect(r.request().postDataJSON()).toEqual({ decision: "reject", request_id: uuid });
      rejected = true;
      return r.fulfill({ json: s.ack });
    },
  });
  await button(page, "Withdraw contribution").click();
  await expect(button(page, "Publish pull request")).toHaveCount(0);
  await button(page, "Confirm withdrawal").click();
  await expect(page.getByText("rejected", { exact: true })).toBeVisible();
  denied = true;
  await button(page, "Refresh contribution").click();
  await expect(page.getByText(/Refresh access to try again/)).toBeVisible();
  await expect(page.getByText(s.pending.head_oid)).toHaveCount(0);
  await expect(page.getByText(s.pending.body)).toHaveCount(0);
});

test("a replayed moderation receipt resolves the current decision and links the issue", async ({
  page,
}) => {
  const requests: unknown[] = [];
  await open(page, list + "/28", {
    [proposals + "/28"]: (r) =>
      r.fulfill({ json: requests.length ? { ...s.issue, state: "accepted", number: 1 } : s.issue }),
    [proposals + "/28/decide"]: (r) => {
      requests.push(r.request().postDataJSON());
      return requests.length === 1 ? r.abort() : r.fulfill({ json: s.ack });
    },
    [repo + "/issues/1/automation"]: mock(s.attribution),
  });
  await button(page, "Publish issue").click();
  await button(page, "Confirm publication").click();
  await button(page, "Retry original decision (accept)").click();
  await link(page, "View issue #1").click();
  await expect(page.locator(".attribution")).toContainText("formatter");
  await capture(page, "attribution-issue");
  expect(requests[0]).toEqual({ decision: "accept", request_id: uuid });
  expect(requests[1]).toEqual(requests[0]);
});

test("visitors get public labels without moderation links or private reads", async ({ page }) => {
  await open(page, pull, {
    [repo]: mock(visitor),
    "/session": mock(f.logout),
    [pull + "/automation"]: mock(s.attribution),
    [repo + "/issues/1/automation"]: (r) => failure(r, 404, "not_found"),
  });
  await expect(page.locator(".attribution")).toContainText("formatter");
  await page.setViewportSize(small);
  await capture(page, "attribution-pull-phone");
  await link(page, "Issues").click();
  await expect(link(page, "Declared contributions")).toHaveCount(0);
  await page.goto(repo + "/issues/1");
  await expect(page.getByText("Automation unknown")).toBeVisible();
  await page.goto(list);
  await expect(page.getByText(/Only repository members/)).toBeVisible();
});

test("older hosts keep general settings and ordinary issue creation usable", async ({ page }) => {
  const missing = (r: Route) => failure(r, 404, "not_found");
  await open(page, settings, {
    [hooks]: missing,
    [api + "/extensions"]: missing,
    [policy]: missing,
    [deliveries]: missing,
    [repo + "/access"]: mock(identity.access),
    [repo + "/audit"]: mock(identity.audit),
    [repo + "/issues"]: (r) => {
      expect(r.request().postDataJSON()).toEqual({
        title: s.issue.title,
        body: s.issue.body,
        request_id: uuid,
      });
      return failure(r, 400, "invalid_input");
    },
  });
  await expect(page.getByText(/Integrations are unavailable/)).toBeVisible();
  await link(page, "General").click();
  await expect(page.getByRole("heading", { name: "Visibility" })).toBeVisible();
  await page.goto(repo + "/issues/new");
  await declare(page, s.issue);
  await expect(page.getByText(/Declarations are unavailable/)).toBeVisible();
  await page.getByLabel("Declare an automated contribution").uncheck();
  await button(page, "Create issue").click();
  await expect(page.getByText("Rejected invalid_input")).toBeVisible();
});

test("a lost policy response retains its original version through access checks and history changes", async ({
  page,
}) => {
  let failed = false;
  const received: unknown[] = [];
  await open(page, settings, {
    ...admin,
    [repo]: (r) => (failed ? failure(r, 503, "service_unavailable") : r.fulfill({ json: f.repo })),
    [policy]: (r) => {
      if (r.request().method() === "GET")
        return r.fulfill({
          json: received.length ? { ...s.policy, version: 1, mode: "allow" } : s.policy,
        });
      received.push(r.request().postDataJSON());
      return received.length === 1 ? r.abort() : r.fulfill({ json: s.ack });
    },
  });
  await page.getByLabel("Automated contributions").selectOption("allow");
  await link(page, "Delivery history for #3").click();
  await expect(page.getByLabel("Subscription ID")).toHaveValue("3");
  await expect(page.getByLabel("Automated contributions")).toHaveValue("allow");
  await button(page, "Save policy").click();
  await expect(button(page, "Retry policy change")).toBeVisible();
  failed = true;
  await button(page, "Refresh access").click();
  await expect(page.getByText(/Could not refresh permissions/)).toBeVisible();
  await expect(button(page, "Retry policy change")).toBeHidden();
  failed = false;
  await button(page, "Retry").click();
  await expect(page.getByText(/Current policy.*Version 1/)).toBeVisible();
  await button(page, "Retry policy change").click();
  await expect(page.getByText(/Policy change acknowledged/)).toBeVisible();
  expect(received).toEqual([{ ...s.set_policy, request_id: uuid }, received[0]]);
});

test("the retry offer expires on an idle delivery page", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-12-13T18:59:00Z") });
  await open(page, settings + "&delivery=26", {
    ...admin,
    [deliveries + "/26"]: mock(s.delivery),
  });
  await page.getByLabel(/duplicate processing/).check();
  await expect(button(page, "Retry delivery now")).toBeEnabled();
  await page.clock.fastForward(61_000);
  await expect(button(page, "Retry delivery now")).toHaveCount(0);
  await expect(page.getByLabel(/duplicate processing/)).toHaveCount(0);
});

test("expiry preserves recovery of the original retry receipt", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-12-13T18:59:00Z") });
  const received: unknown[] = [];
  await open(page, settings + "&delivery=26", {
    ...admin,
    [deliveries + "/26"]: mock(s.delivery),
    [deliveries + "/26/retry"]: (r) => {
      received.push(r.request().postDataJSON());
      return received.length === 1 ? r.abort() : r.fulfill({ json: s.ack });
    },
  });
  await page.getByLabel(/duplicate processing/).check();
  await button(page, "Retry delivery now").click();
  await expect(button(page, "Retry original request")).toBeVisible();
  await page.clock.fastForward(61_000);
  await button(page, "Retry original request").click();
  await expect(page.getByText(/Retry request acknowledged/)).toBeVisible();
  expect(received).toEqual([{ ...s.retry, request_id: uuid }, received[0]]);
});

test("a superseded attempt requires new confirmation and an interrupted sending attempt cannot be retried", async ({
  page,
}) => {
  await page.addInitScript(() => {
    Date.now = () => Date.parse("2026-12-12T19:01:10Z");
  });
  const received: unknown[] = [];
  await open(page, settings + "&delivery=26", {
    ...admin,
    [deliveries + "/26"]: (r) =>
      r.fulfill({ json: [s.delivery, s.retryable, s.sending][received.length] }),
    [deliveries + "/26/retry"]: (r) => {
      received.push(r.request().postDataJSON());
      return failure(r, 409, "delivery_unavailable");
    },
  });
  const confirm = page.getByLabel(/duplicate processing/);
  await confirm.check();
  await button(page, "Retry delivery now").click();
  await expect(page.getByText(/HTTP 429/)).toBeVisible();
  await expect(confirm).not.toBeChecked();
  await confirm.check();
  await button(page, "Retry delivery now").click();
  await expect(page.getByText("#2 · sending")).toBeVisible();
  await expect(confirm).toHaveCount(0);
  expect(received).toEqual([
    { attempt: "1", request_id: uuid },
    { attempt: "2", request_id: uuid },
  ]);
});

test("slow issue submission locks editing, blocks repeated activation and protects the draft on navigation", async ({
  page,
}) => {
  let resume!: () => void;
  const gate = new Promise<void>((resolve) => (resume = resolve));
  let sent = 0;
  await open(page, repo + "/issues/new", {
    [policy]: mock(s.policy),
    [proposals]: async (r) => {
      sent++;
      await gate;
      await failure(r, 413, "limit_exceeded");
    },
  });
  await declare(page, s.issue);
  await page.getByLabel("Confirm private submission").check();
  await button(page, "Submit contribution").press("Enter");
  try {
    await expect(button(page, "Submitting…")).toBeDisabled();
    await expect(page.getByLabel("Description")).not.toBeEditable();
    await page.keyboard.press("Enter");
    await link(page, "Cancel").click();
    await button(page, "Stay").click();
  } finally {
    resume();
  }
  await expect(page.getByText("Rejected limit_exceeded")).toBeVisible();
  expect(sent).toBe(1);
  await expect(page.getByLabel("Description")).toHaveValue(s.issue.body);
  await expect(page.getByLabel("Tool name")).toBeEditable();
});

test("a new branch unlocks the pull preview without losing the draft or silently reusing consent", async ({
  page,
}) => {
  let available = false;
  await page.setViewportSize(small);
  await open(page, repo + "/pulls/new", {
    [policy]: mock(s.policy),
    [repo + "/branches"]: (r) => r.fulfill({ json: available ? f.branches : { items: [] } }),
    [repo + "/branch"]: (r, q) =>
      r.fulfill({ json: f.branches.items.find((b) => b.name === q.get("name")) }),
  });
  await declare(page, s.pending);
  await expect(page.getByText(/Select two different branches/)).toBeVisible();
  await expect(button(page, "Submit contribution")).toBeDisabled();
  available = true;
  await button(page, "Refresh branches").click();
  await page.getByLabel("Confirm private submission").check();
  await expect(page.getByLabel("Description")).toHaveValue(s.pending.body);
  await page.getByLabel("Title").fill("Revised title");
  await expect(page.getByLabel("Confirm private submission")).not.toBeChecked();
  await expect(button(page, "Submit contribution")).toBeDisabled();
  await capture(page, "integration-pull-phone");
});
