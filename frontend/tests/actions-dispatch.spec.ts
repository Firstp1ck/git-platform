import { expect, test, type Page, type Route } from "@playwright/test";
import a from "../../wiki/fixtures/actions.json" with { type: "json" };
import f from "../../wiki/fixtures/responses.json" with { type: "json" };
import { open, repo, capture, fits, failure } from "./fixtures";

const api = repo + "/actions";
const page13 = api + "/13/dispatch";
const dispatch13 = api + "/13/dispatch";
const ci = ".github/workflows/ci.yml";
const other = ".github/workflows/release.yml";
const lint = ".github/workflows/lint.yml";
const sha = "5".repeat(40);
const newer = "6".repeat(40);
const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/;
const mock = (json: unknown) => (r: Route) => r.fulfill({ json });
const button = (p: Page, name: string) => p.getByRole("button", { name, exact: true });
const confirmPanel = (p: Page) => p.locator(".dispatch-confirm");
const status = (p: Page) => p.locator(".dispatch-status");
const writer = { ...f.repo, role: "writer", can_push: true, can_administer: false };
const reader = { ...f.repo, role: "reader", can_push: false, can_administer: false };

const summary = <T extends { pins?: unknown }>({ pins: _, ...rest }: T) => rest;
// ci.yml #13 v3 allows workflow_dispatch; release.yml is disabled; lint.yml only runs on push.
const list = {
  items: [
    summary(a.approved),
    summary({ ...a.approved, id: 14, version: 1, path: lint, triggers: ["push"] }),
    summary({ ...a.disabled, id: 9, version: 2, path: other, files: a.approved.files }),
  ],
};
const newerList = {
  items: [
    summary({ ...a.approved, id: 15, version: 4, source_commit: newer }),
    ...list.items.slice(1),
  ],
};
// The shared receipt, retargeted to policy #13 v3 and the signed-in writer.
function receipt(
  inputs: Record<string, unknown> = a.dispatched.latest_attempt.inputs,
  commit = sha,
) {
  const value = structuredClone(a.dispatched);
  value.path = ci;
  value.source_commit = commit;
  Object.assign(value.latest_attempt, {
    actor: "lab",
    triggering_actor: "lab",
    policy_id: 13,
    policy_version: 3,
    inputs,
  });
  return value;
}

type Body = { ref: string; inputs: Record<string, unknown>; request_id: string };
type Reply = (r: Route) => Promise<void> | void;
function recorder(sent: Body[], reply: () => Reply) {
  return async (r: Route) => {
    expect(r.request().method()).toBe("POST");
    expect(r.request().headers()["content-type"]).toBe("application/json");
    expect(new URL(r.request().url()).search).toBe("");
    sent.push(r.request().postDataJSON());
    await reply()(r);
  };
}
function held(json: unknown) {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => (release = resolve));
  const reply: Reply = async (r) => {
    await gate;
    await r.fulfill({ json }).catch(() => {});
  };
  return { reply, release };
}
function listing(state: { list: unknown; reads: number; down?: boolean }) {
  return (r: Route) => {
    state.reads++;
    if (state.down)
      return r.fulfill({
        status: 503,
        json: { code: "service_unavailable", detail: "List offline" },
      });
    return r.fulfill({ json: state.list });
  };
}
function expectBodies(bodies: Body[], count: number) {
  expect(bodies).toHaveLength(count);
  for (const body of bodies) {
    expect(Object.keys(body)).toEqual(["ref", "inputs", "request_id"]);
    expect(body.request_id).toMatch(uuid);
    expect(JSON.stringify(body)).toBe(JSON.stringify(bodies[0]));
  }
}
async function addInput(p: Page, name: string, type: "Text" | "Number" | "Boolean", value: string) {
  await button(p, "Add input").click();
  const n = await p.locator(".dispatch-input").count();
  await p.getByRole("textbox", { name: "Input " + n + " name" }).fill(name);
  await p.getByRole("combobox", { name: "Input " + n + " type" }).selectOption({ label: type });
  if (type === "Boolean")
    await p.getByRole("combobox", { name: "Input " + n + " value" }).selectOption(value);
  else await p.getByRole("textbox", { name: "Input " + n + " value" }).fill(value);
}
async function sharedInputs(p: Page) {
  await addInput(p, "greeting", "Text", "");
  await addInput(p, "verbose", "Boolean", "false");
  await addInput(p, "ratio", "Number", "0.5");
  await addInput(p, "level", "Text", "high");
}
async function review(p: Page) {
  await button(p, "Review run").click();
  await expect(confirmPanel(p)).toBeVisible();
}

test("a writer follows the list link by keyboard, reviews typed inputs and starts one exact run", async ({
  page,
}) => {
  const sent: Body[] = [];
  await open(page, api, {
    [repo]: mock(writer),
    [api]: mock(list),
    [dispatch13]: recorder(sent, () => mock(receipt())),
  });
  const rows = page.getByRole("article");
  await expect(rows).toHaveCount(3);
  // Only the enabled row with workflow_dispatch links to a run.
  await expect(page.getByRole("link", { name: "Run workflow", exact: true })).toHaveCount(1);
  await expect(rows.nth(1).getByRole("link", { name: "Run workflow" })).toHaveCount(0);
  await expect(rows.nth(2).getByRole("link", { name: "Run workflow" })).toHaveCount(0);
  const link = rows.first().getByRole("link", { name: "Run workflow" });
  await expect(link).toHaveAttribute("href", page13);
  await expect(link).toHaveAccessibleDescription(ci);
  await link.focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(page13);
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Run workflow");
  await expect(page.getByRole("heading", { level: 2, name: ci })).toBeVisible();
  const commit = page.getByRole("textbox", { name: "Commit" });
  await expect(commit).toHaveValue(sha);
  await expect(page.getByText("Inputs are recorded with the run")).toBeVisible();
  await expect(page.getByText("Never enter secrets here")).toBeVisible();

  await sharedInputs(page);
  // Enter in any field starts nothing.
  await page.getByRole("textbox", { name: "Input 4 value" }).press("Enter");
  await commit.press("Enter");
  await expect(confirmPanel(page)).toHaveCount(0);

  await review(page);
  const shown = confirmPanel(page);
  await expect(button(page, "Cancel")).toBeFocused();
  await expect(shown).toContainText(ci);
  await expect(shown).toContainText("Version 3 · Policy #13");
  await expect(shown).toContainText(sha);
  await expect(shown).not.toContainText("differs from the approved commit");
  for (const line of ["greeting text", "verbose boolean", "ratio number", "level text"])
    await expect(shown).toContainText(line);
  // Values are never echoed in the confirmation.
  await expect(shown).not.toContainText("high");
  await expect(shown).toContainText("visible to repository members");
  await expect(shown).toContainText("Do not include secrets");
  await expect(shown).toContainText("cannot undo the run");
  // The fields are frozen while the confirmation is open.
  await expect(page.getByRole("textbox", { name: "Input 4 value" })).toHaveAttribute(
    "readonly",
    "",
  );
  await page.keyboard.press("Escape");
  await expect(shown).toHaveCount(0);
  await expect(button(page, "Review run")).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(button(page, "Cancel")).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(shown).toHaveCount(0);
  await page.waitForTimeout(150);
  expect(sent).toEqual([]);

  await review(page);
  await button(page, "Start run").focus();
  await page.keyboard.press("Enter");
  await expect(status(page).getByRole("heading")).toHaveText("Run recorded");
  await expect(status(page)).toBeFocused();
  expectBodies(sent, 1);
  expect(JSON.stringify(sent[0]!.inputs)).toBe(JSON.stringify(a.dispatch_request.inputs));
  expect(sent[0]!.ref).toBe(sha);
  const done = status(page);
  await expect(done).toContainText("run #3 (ID 51)");
  await expect(done).toContainText("waiting");
  await expect(done).toContainText(sha);
  await expect(done).toContainText("Version 3 · Policy #13");
  await expect(done).toContainText("manual by lab");
  await expect(done).toContainText("5 values, including defaults");
  await expect(done).toContainText("Jobs at admission");
  await expect(done).toContainText("None recorded");
  await expect(done).toContainText("may have changed since");
  await expect(done).toContainText("does not show that a job has run");
  // The only link opens the recorded Actions run, never the native Runs page, and no request
  // ID once the run is confirmed.
  await expect(done.getByRole("link")).toHaveCount(1);
  await expect(done.getByRole("link", { name: "View Actions run #3" })).toHaveAttribute(
    "href",
    repo + "/actions/runs/51",
  );
  await expect(done.locator(`a[href^="${repo}/runs"]`)).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText(sent[0]!.request_id);
  await capture(page, "actions-dispatch-done");
  // Nothing supplied leaves the page through the URL or browser storage.
  expect(page.url()).toBe("http://127.0.0.1:8000" + page13);
  const stored = await page.evaluate(() => JSON.stringify({ ...localStorage, ...sessionStorage }));
  expect(stored).not.toContain("ratio");
  expect(stored).not.toContain("high");
  await button(page, "Done").click();
  await expect(status(page)).toHaveCount(0);
  // The draft stays for another run, which needs a fresh review and request ID.
  await expect(page.getByRole("textbox", { name: "Input 4 value" })).toHaveValue("high");
  await review(page);
  await button(page, "Start run").click();
  await expect(status(page).getByRole("heading")).toHaveText("Run recorded");
  expect(sent).toHaveLength(2);
  expect(sent[1]!.request_id).not.toBe(sent[0]!.request_id);
});

test("values keep their types and Unicode, and a different full commit is confirmed explicitly", async ({
  page,
}) => {
  const sent: Body[] = [];
  // JSON.parse keeps __proto__ as an own key; an object literal would not.
  const inputs = JSON.parse(
    '{"zero":0,"off":false,"empty":"","text":"🌿 Ａ","__proto__":"data","n":-1.25}',
  );
  await open(page, page13, {
    [api]: mock(list),
    [dispatch13]: recorder(sent, () => mock(receipt(inputs, newer))),
  });
  await addInput(page, "zero", "Number", "0");
  await addInput(page, "off", "Boolean", "false");
  await addInput(page, "empty", "Text", "");
  await addInput(page, "text", "Text", "🌿 Ａ");
  await addInput(page, "__proto__", "Text", "data");
  await addInput(page, "n", "Number", "-1.25");
  const commit = page.getByRole("textbox", { name: "Commit" });
  const upper = "abcdef0123".repeat(4);
  await commit.fill(upper.toUpperCase());
  await expect(page.getByText("This differs from the approved commit.")).toBeVisible();
  await button(page, "Review run").click();
  await expect(page.getByRole("alert")).toContainText("full 40-character commit ID in lowercase");
  await expect(commit).toBeFocused();
  await expect(commit).toHaveAttribute("aria-invalid", "true");
  await commit.fill(newer + "a");
  await expect(commit).toHaveValue(newer + "a");
  await button(page, "Review run").click();
  await expect(page.getByRole("alert")).toContainText("full 40-character");
  await expect(confirmPanel(page)).toHaveCount(0);
  await commit.fill(newer.slice(0, 39));
  await button(page, "Review run").click();
  await expect(page.getByRole("alert")).toContainText("full 40-character");
  await button(page, "Use approved commit").click();
  await expect(commit).toHaveValue(sha);
  await commit.fill(newer);
  await review(page);
  await expect(confirmPanel(page)).toContainText(newer);
  await expect(confirmPanel(page)).toContainText("differs from the approved commit");
  await button(page, "Start run").click();
  await expect(status(page).getByRole("heading")).toHaveText("Run recorded");
  expectBodies(sent, 1);
  expect(sent[0]!.ref).toBe(newer);
  expect(JSON.stringify(sent[0]!.inputs)).toBe(JSON.stringify(inputs));
  // The raw body keeps __proto__ as an ordinary key.
  expect(Object.keys(sent[0]!.inputs)).toEqual(["zero", "off", "empty", "text", "__proto__", "n"]);
});

test("invalid rows are refused locally with the field focused and nothing sent", async ({
  page,
}) => {
  const sent: Body[] = [];
  await open(page, page13, {
    [api]: mock(list),
    [dispatch13]: recorder(sent, () => mock(receipt())),
  });
  await button(page, "Add input").click();
  await button(page, "Review run").click();
  await expect(page.getByRole("alert")).toHaveText("Input 1 needs a name.");
  await expect(page.getByRole("textbox", { name: "Input 1 name" })).toBeFocused();
  await page.getByRole("textbox", { name: "Input 1 name" }).fill("a");
  await addInput(page, "a", "Text", "x");
  await button(page, "Review run").click();
  await expect(page.getByRole("alert")).toContainText("Input 2 repeats");
  await expect(page.getByRole("textbox", { name: "Input 2 name" })).toBeFocused();
  await page.getByRole("textbox", { name: "Input 2 name" }).fill("b");
  await page.getByRole("combobox", { name: "Input 2 type" }).selectOption({ label: "Number" });
  for (const bad of ["", "abc", "9007199254740993", "1e400"]) {
    await page.getByRole("textbox", { name: "Input 2 value" }).fill(bad);
    await button(page, "Review run").click();
    await expect(page.getByRole("alert")).toContainText("finite decimal number");
    await expect(page.getByRole("textbox", { name: "Input 2 value" })).toBeFocused();
  }
  await page.getByRole("textbox", { name: "Input 2 value" }).fill("2");
  // The whole request, envelope included, must stay within 1 MiB.
  await page.getByRole("combobox", { name: "Input 2 type" }).selectOption({ label: "Text" });
  await page
    .getByRole("textbox", { name: "Input 2 value" })
    .evaluate((input: HTMLInputElement, size) => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
      setter.call(input, "x".repeat(size));
      input.dispatchEvent(new Event("input", { bubbles: true }));
    }, 1024 * 1024);
  await button(page, "Review run").click();
  await expect(page.getByRole("alert")).toContainText("1 MiB limit");
  await button(page, "Remove input 2").click();
  await expect(page.locator(".dispatch-input")).toHaveCount(1);
  await review(page);
  await page.waitForTimeout(150);
  expect(sent).toEqual([]);
});

test("readers, visitors and guests get no form and no write", async ({ page }) => {
  const sent: Body[] = [];
  let current: unknown = reader;
  let session: unknown = f.session;
  await open(page, api, {
    "/session": (r) => r.fulfill({ json: session }),
    [repo]: (r) => r.fulfill({ json: current }),
    [api]: mock(list),
    [dispatch13]: recorder(sent, () => mock(receipt())),
  });
  await expect(page.getByRole("article")).toHaveCount(3);
  await expect(page.getByRole("link", { name: "Run workflow" })).toHaveCount(0);
  await page.goto(page13);
  await expect(page.getByRole("alert")).toContainText("needs write access");
  await expect(page.getByRole("textbox", { name: "Commit" })).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText(ci);
  current = { ...reader, role: "visitor" };
  await page.goto(page13);
  await expect(page.getByRole("alert")).toContainText("Only repository members");
  session = { ...f.session, user: null };
  current = { ...reader, role: "visitor", visibility: "public" };
  await page.goto(page13);
  const signIn = page.getByRole("alert").getByRole("link", { name: "Sign in", exact: true });
  await expect(signIn).toHaveAttribute("href", "/login?next=" + encodeURIComponent(page13));
  await expect(page.getByRole("textbox", { name: "Commit" })).toHaveCount(0);
  expect(sent).toEqual([]);
});

test("direct loads check the latest list and refuse stale, disabled, manual-less and unknown policies", async ({
  page,
}) => {
  const sent: Body[] = [];
  let reply: Reply = mock(list);
  await open(page, page13, {
    [api]: async (r) => reply(r),
    [api + "/9/dispatch"]: recorder(sent, () => mock(receipt())),
    [api + "/14/dispatch"]: recorder(sent, () => mock(receipt())),
    [dispatch13]: recorder(sent, () => mock(receipt())),
  });
  await expect(page.getByRole("textbox", { name: "Commit" })).toHaveValue(sha);
  const form = page.getByRole("textbox", { name: "Commit" });
  for (const [path, text] of [
    [api + "/9/dispatch", "is disabled"],
    [api + "/14/dispatch", "does not allow manual runs"],
    [api + "/12/dispatch", "not the latest version"],
  ]) {
    await page.goto(path!);
    await expect(page.getByRole("status").filter({ hasText: text! })).toBeVisible();
    await expect(form).toHaveCount(0);
  }
  for (const path of [api + "/0/dispatch", api + "/x/dispatch", api + "/013/dispatch"]) {
    await page.goto(path);
    await expect(page.getByRole("heading", { name: "Page not found" })).toBeVisible();
  }
  // A newer approval replaces the row, so the old ID offers nothing.
  reply = mock(newerList);
  await page.goto(page13);
  await expect(
    page.getByRole("status").filter({ hasText: "Policy #13 is not the latest version" }),
  ).toBeVisible();
  // Older servers and unavailable lists never fall through to a form.
  reply = (r) => failure(r, 404, "not_found");
  await page.goto(page13);
  await expect(page.getByText("Actions policies are unavailable on this server")).toBeVisible();
  await expect(form).toHaveCount(0);
  reply = (r) => r.fulfill({ status: 500, json: { code: "server_error", detail: "Down" } });
  await page.goto(page13);
  await expect(page.getByRole("alert")).toContainText("a new run cannot be started");
  await expect(form).toHaveCount(0);
  reply = mock({ items: [{ ...list.items[0], executable: true }] });
  await page.goto(page13);
  await expect(page.getByRole("alert")).toContainText("unexpected response");
  await expect(form).toHaveCount(0);
  reply = mock(list);
  await button(page, "Retry").click();
  await expect(form).toHaveValue(sha);
  expect(sent).toEqual([]);
});

test("a lost reply keeps the original request for identical retries through a newer policy, list outage, session check and rate limit", async ({
  page,
}) => {
  const sent: Body[] = [];
  const state = { list: list as unknown, reads: 0, down: false };
  let reply: Reply = (r) => r.abort("failed");
  await open(page, page13, {
    [api]: listing(state),
    [dispatch13]: recorder(sent, () => reply),
  });
  await sharedInputs(page);
  await review(page);
  await button(page, "Start run").click();
  const shown = status(page);
  await expect(shown.getByRole("heading")).toHaveText("Run result unknown");
  await expect(shown.getByRole("alert")).toContainText("may or may not have started");
  const id = sent[0]!.request_id;
  await expect(shown).toContainText(id);
  await expect(shown).toContainText("never targets a newer version");
  // Edits and a second run stay locked while the result is unknown.
  await expect(page.getByRole("textbox", { name: "Input 4 value" })).toHaveAttribute(
    "readonly",
    "",
  );
  await expect(button(page, "Review run")).toHaveCount(0);
  await expect(confirmPanel(page)).toHaveCount(0);
  await capture(page, "actions-dispatch-uncertain");

  state.list = newerList;
  await button(page, "Refresh policy").click();
  await expect(
    page.getByRole("status").filter({ hasText: "Policy #13 is not the latest version" }),
  ).toBeVisible();
  await expect(shown).toContainText(id);
  reply = mock({ ...receipt(), source_commit: newer });
  await button(page, "Retry run request").click();
  await expect(shown.getByRole("alert")).toContainText("did not confirm a run for policy #13");
  reply = mock(receipt({ ...a.dispatched.latest_attempt.inputs, verbose: true }));
  await button(page, "Retry run request").click();
  await expect(shown.getByRole("alert")).toContainText("did not confirm");
  reply = (r) => failure(r, 502, "bad_gateway");
  await button(page, "Retry run request").click();
  await expect(shown.getByRole("alert")).toContainText("may or may not have started");
  reply = (r) => failure(r, 403, "csrf_failed");
  await button(page, "Retry run request").click();
  await expect(shown.getByRole("alert")).toContainText("recover the original result");
  await expect(shown).toContainText(id);
  reply = (r) => failure(r, 429, "rate_limited");
  await button(page, "Retry run request").click();
  await expect(shown.getByRole("alert")).toContainText("Too many attempts");
  await expect(shown).toContainText(id);
  state.down = true;
  await button(page, "Refresh policy").click();
  await expect(page.getByText("List offline")).toBeVisible();
  await expect(shown).toContainText(id);
  reply = mock(receipt());
  await button(page, "Retry run request").click();
  await expect(shown.getByRole("heading")).toHaveText("Run recorded");
  expectBodies(sent, 7);
  expect(sent[0]!.ref).toBe(sha);
  await expect(page.locator("body")).not.toContainText(id);
});

test("an unexpected job or a reflected server error preserves the original retry", async ({
  page,
}) => {
  const sent: Body[] = [];
  const data = receipt({ greeting: "private-value" });
  const malformed = structuredClone(data);
  Object.assign(malformed.latest_attempt, {
    jobs: [{ id: 4, job_id: "build", status: "nonsense", reused_from: null }],
  });
  let reply: Reply = mock(malformed);
  await open(page, page13, {
    [api]: mock(list),
    [dispatch13]: recorder(sent, () => reply),
  });
  await addInput(page, "greeting", "Text", "private-value");
  await review(page);
  await button(page, "Start run").click();
  const shown = status(page);
  await expect(shown.getByRole("alert")).toContainText("did not confirm");
  const id = sent[0]!.request_id;
  await expect(shown).toContainText(id);
  reply = (r) =>
    r.fulfill({
      status: 502,
      json: { code: "actions_input_type", detail: "Input greeting got private-value" },
    });
  await button(page, "Retry run request").click();
  await expect(shown.getByRole("alert")).toContainText("server did not confirm");
  await expect(shown).not.toContainText("private-value");
  await expect(shown).toContainText(id);
  reply = mock(data);
  await button(page, "Retry run request").click();
  await expect(shown.getByRole("heading")).toHaveText("Run recorded");
  expectBodies(sent, 3);
});

test("definitive refusals explain recovery without echoing values and unlock the draft", async ({
  page,
}) => {
  const sent: Body[] = [];
  const state = { list: list as unknown, reads: 0 };
  let reply: Reply = () => {};
  await open(page, page13, {
    [api]: listing(state),
    [dispatch13]: recorder(sent, () => reply),
  });
  await addInput(page, "token", "Text", "hunter2-value");
  const cases: [Reply, string][] = [
    [(r) => r.fulfill({ status: 409, json: a.execution_disabled }), "execution is disabled"],
    [(r) => r.fulfill({ status: 409, json: a.pool_unavailable }), "No enabled runner pool"],
    [
      (r) =>
        r.fulfill({
          status: 400,
          json: { code: "actions_input_type", detail: "Input 'token' got hunter2-value" },
        }),
      "type the workflow does not accept",
    ],
    [(r) => r.fulfill({ status: 400, json: a.input_unknown }), "does not declare"],
    [(r) => r.fulfill({ status: 409, json: a.approval_mismatch }), "differ from the approved"],
    [(r) => r.fulfill({ status: 409, json: a.request_id_conflict }), "already used this request"],
    [(r) => failure(r, 409, "actions_trigger_not_approved"), "does not allow manual runs"],
    [(r) => failure(r, 409, "actions_queue_full"), "limit of waiting runs"],
    [(r) => failure(r, 404, "workflow_not_found"), "does not exist at this commit"],
    [(r) => failure(r, 413, "too_large"), "size limit"],
    [(r) => failure(r, 400, "invalid_input"), "refused the request fields"],
    [(r) => failure(r, 403, "csrf_failed"), "Review the run again after the session"],
  ];
  for (const [next, text] of cases) {
    reply = next;
    await review(page);
    await button(page, "Start run").click();
    await expect(status(page).getByRole("heading")).toHaveText("Run request refused");
    await expect(status(page).getByRole("alert")).toContainText(text);
    await expect(status(page)).toContainText("Nothing was started");
    await expect(page.locator("body")).not.toContainText(sent.at(-1)!.request_id);
    await expect(page.locator(".dispatch-status")).not.toContainText("hunter2");
    // A refused request leaves the draft editable and needs no retry.
    await expect(button(page, "Retry run request")).toHaveCount(0);
    await expect(page.getByRole("textbox", { name: "Input 1 value" })).not.toHaveAttribute(
      "readonly",
      "",
    );
    await button(page, "Dismiss").click();
    await expect(status(page)).toHaveCount(0);
  }
  expect(new Set(sent.map((body) => body.request_id)).size).toBe(cases.length);

  // A stale policy refreshes the list, which then offers no form for the old ID.
  const reads = state.reads;
  state.list = newerList;
  reply = (r) => r.fulfill({ status: 409, json: a.policy_changed });
  await review(page);
  await button(page, "Start run").click();
  await expect(status(page).getByRole("alert")).toContainText("newer version replaced policy #13");
  await expect(
    page.getByRole("status").filter({ hasText: "not the latest version" }),
  ).toBeVisible();
  expect(state.reads).toBeGreaterThan(reads);
  await expect(page.getByRole("textbox", { name: "Commit" })).toHaveCount(0);
});

test("a pending run survives a routine recheck hidden, ignores double submits and guards leaving", async ({
  page,
}) => {
  const sent: Body[] = [];
  const slow = held(receipt());
  let gate: Promise<void> | undefined;
  await open(page, page13, {
    [repo]: async (r) => {
      if (gate) await gate;
      await r.fulfill({ json: writer }).catch(() => {});
    },
    [api]: mock(list),
    [dispatch13]: recorder(sent, () => slow.reply),
  });
  await sharedInputs(page);
  await review(page);
  await button(page, "Start run").dblclick();
  await expect(status(page).getByRole("heading")).toHaveText("Starting run");
  await expect(button(page, "Start run")).toHaveCount(0);
  let resume!: () => void;
  gate = new Promise((resolve) => (resume = resolve));
  await button(page, "Refresh policy").click();
  await expect(page.getByText("Checking access…")).toBeVisible();
  await expect(status(page)).toHaveCount(0);
  await expect(page.getByRole("textbox", { name: "Commit" })).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText(ci);
  resume();
  gate = undefined;
  await expect(status(page).getByRole("heading")).toHaveText("Starting run");
  // Leaving is guarded while the result is pending.
  await page.getByRole("link", { name: "Back to Actions" }).first().click();
  const guard = page.getByRole("alert").filter({ hasText: "Leaving discards this run request" });
  await expect(guard).toBeVisible();
  await guard.getByRole("button", { name: "Stay" }).click();
  await expect(page).toHaveURL(page13);
  slow.release();
  await expect(status(page).getByRole("heading")).toHaveText("Run recorded");
  await page.waitForTimeout(200);
  expectBodies(sent, 1);
  // A settled run no longer guards navigation.
  await page.getByRole("link", { name: "Back to Actions" }).first().click();
  await expect(page).toHaveURL(api);
});

test("losing push access or leaving discards an unknown result, and late replies are ignored", async ({
  page,
}) => {
  let current: unknown = writer;
  const sent: Body[] = [];
  let reply: Reply = (r) => r.abort("failed");
  await open(page, page13, {
    [repo]: (r) => r.fulfill({ json: current }),
    [api]: mock(list),
    [dispatch13]: recorder(sent, () => reply),
  });
  await addInput(page, "level", "Text", "high");
  await review(page);
  await button(page, "Start run").click();
  const id = sent[0]!.request_id;
  await expect(status(page)).toContainText(id);
  current = reader;
  await button(page, "Refresh policy").click();
  await expect(page.getByRole("alert")).toContainText("needs write access");
  await expect(status(page)).toHaveCount(0);
  current = writer;
  await page.getByRole("button", { name: "Refresh access" }).click();
  await expect(page.getByRole("textbox", { name: "Commit" })).toBeVisible();
  await expect(page.locator("body")).not.toContainText(id);
  await expect(status(page)).toHaveCount(0);
  // The draft was private to the lost access and is gone too.
  await expect(page.locator(".dispatch-input")).toHaveCount(0);

  // A pending request abandoned by leaving cannot reappear on return.
  const slow = held(receipt({ level: "high" }));
  reply = slow.reply;
  await addInput(page, "level", "Text", "high");
  await review(page);
  await button(page, "Start run").click();
  await expect(status(page).getByRole("heading")).toHaveText("Starting run");
  await page.getByRole("link", { name: "Back to Actions" }).first().click();
  const guard = page.getByRole("alert").filter({ hasText: "Leaving discards this run request" });
  await guard.getByRole("button", { name: "Leave page" }).click();
  await expect(page).toHaveURL(api);
  // An immediate Back right after leaving is swallowed by the router; the
  // existing disable flow behaves the same, so wait for the list to settle.
  await expect(page.getByRole("article")).toHaveCount(3);
  slow.release();
  await page.goBack();
  await expect(page.getByRole("textbox", { name: "Commit" })).toBeVisible();
  await page.waitForTimeout(300);
  await expect(status(page)).toHaveCount(0);
  await expect(page.locator(".dispatch-input")).toHaveCount(0);
  expect(sent).toHaveLength(2);
});

test("a refused run with lost access rechecks and drops private state", async ({ page }) => {
  let current: unknown = writer;
  const sent: Body[] = [];
  await open(page, page13, {
    [repo]: (r) => r.fulfill({ json: current }),
    [api]: mock(list),
    [dispatch13]: recorder(sent, () => (r) => {
      current = reader;
      return failure(r, 403, "forbidden");
    }),
  });
  await review(page);
  await button(page, "Start run").click();
  await expect(page.getByRole("alert").first()).toContainText(
    /needs write access|Only repository members/,
  );
  await expect(status(page)).toHaveCount(0);
  await expect(page.getByRole("textbox", { name: "Commit" })).toHaveCount(0);
  expect(sent).toHaveLength(1);
});

test("the form, confirmation and receipt fit at 320px and desktop in light and dark", async ({
  page,
}) => {
  const long = ".github/workflows/" + "release-and-deploy-".repeat(11) + "final.yml";
  const row = { ...summary(a.approved), path: long };
  await open(page, page13, {
    [api]: mock({ items: [row] }),
    [dispatch13]: mock({
      ...receipt({ "a-very-long-input-name-that-keeps-going-and-going": "value", flag: true }),
      path: long,
    }),
  });
  const longName = "a-very-long-input-name-that-keeps-going-and-going";
  await addInput(page, longName, "Text", "value");
  await addInput(page, "flag", "Boolean", "true");
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.setViewportSize({ width: 320, height: 780 });
    await fits(page);
    await capture(page, "actions-dispatch-form-phone-" + scheme);
    await page.setViewportSize({ width: 1280, height: 820 });
    await fits(page);
  }
  await review(page);
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.setViewportSize({ width: 320, height: 780 });
    await fits(page);
    for (const name of ["Cancel", "Start run"]) {
      const box = await button(page, name).boundingBox();
      expect(box!.x + box!.width).toBeLessThanOrEqual(320);
    }
    await capture(page, "actions-dispatch-confirm-phone-" + scheme);
    await page.setViewportSize({ width: 1280, height: 820 });
    await fits(page);
    await capture(page, "actions-dispatch-confirm-desktop-" + scheme);
  }
  await button(page, "Start run").click();
  await expect(status(page).getByRole("heading")).toHaveText("Run recorded");
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.setViewportSize({ width: 320, height: 780 });
    await fits(page);
    const done = await button(page, "Done").boundingBox();
    expect(done!.x + done!.width).toBeLessThanOrEqual(320);
    await capture(page, "actions-dispatch-receipt-phone-" + scheme);
    await page.setViewportSize({ width: 1280, height: 820 });
    await fits(page);
  }
});
