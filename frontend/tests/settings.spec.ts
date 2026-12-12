import { expect, test, type Route } from "@playwright/test";
import identity from "../../docs/fixtures/identity.json" with { type: "json" };
import { capture, failure, fits, open, repo } from "./fixtures";

const settings = repo + "/settings",
  access = repo + "/access",
  audit = repo + "/audit",
  teams = repo + "/teams";

test("publication requires the exact target in both directions and retries the original receipt", async ({
  page,
}) => {
  const writes: Record<string, string>[] = [];
  let visibility = "private";
  await open(page, settings, {
    [repo]: (r) => r.fulfill({ json: { ...identity.private, visibility } }),
    [access]: (r) => r.fulfill({ json: identity.access }),
    [audit]: (r) => r.fulfill({ json: identity.audit }),
    [repo + "/visibility"]: (r) => {
      const body = r.request().postDataJSON();
      writes.push(body);
      visibility = body.visibility;
      if (writes.length === 1) return r.abort();
      return r.fulfill({ json: identity.ack });
    },
  });
  await expect(page.getByText(/reachable branches/)).toBeVisible();
  await expect(page.getByText(/cannot recall/)).toBeVisible();
  const field = page.getByLabel("Confirm repository name");
  const publish = page.getByText("Make public", { exact: true });
  await field.fill("lab/Relay");
  await expect(publish).toBeDisabled();
  await field.fill("lab/relay");
  await field.press("Enter");
  await expect(page.getByText(/result is uncertain/)).toBeVisible();
  await expect(field).toBeDisabled();
  await page.getByRole("button", { name: "Retry Make lab/relay public" }).click();
  const hide = page.getByText("Make private", { exact: true });
  await expect(hide).toBeDisabled();
  await expect(field).toHaveValue("");
  await field.fill("lab/relay");
  await hide.click();
  await expect(publish).toBeDisabled();
  expect(writes[0]).toEqual({
    confirm: "lab/relay",
    visibility: "public",
    request_id: expect.stringMatching(/^[a-f0-9-]{36}$/),
  });
  expect(writes[1]).toEqual(writes[0]);
  expect(writes[2]).toMatchObject({ visibility: "private", confirm: "lab/relay" });
  expect(writes[2]?.request_id).not.toBe(writes[0]?.request_id);
});

test("direct pages, inherited roles, request decisions, team changes and literal audit events", async ({
  page,
}) => {
  const data = structuredClone(identity.access);
  const requests: Record<string, string>[] = [];
  let reject = true;
  function write(r: Route) {
    const body = r.request().postDataJSON();
    requests.push(body);
    return body;
  }
  await open(page, settings, {
    [access]: (r, q) => {
      if (r.request().method() === "GET") {
        const after = q.get("after");
        return r.fulfill({
          json:
            after === "alex"
              ? { ...data, members: [{ user: "zoe", role: "writer" }] }
              : { ...data, next: "alex" },
        });
      }
      const { user, role } = write(r);
      data.members = data.members.filter((m) => m.user !== user);
      if (role !== "none") data.members.push({ user, role });
      return r.fulfill({ json: identity.ack });
    },
    [audit]: (r, q) =>
      r.fulfill({
        json:
          q.get("before") === "1"
            ? {
                items: [{ ...identity.audit.items[0], subject: "<button>Grant</button>" }],
                next: null,
              }
            : { ...identity.audit, next: 1 },
      }),
    [teams]: (r) => {
      const { name, role } = write(r);
      data.teams = data.teams.filter((t) => t.name !== name);
      if (role !== "none") data.teams.push({ name, role, members: [] });
      return r.fulfill({ json: identity.ack });
    },
    [teams + "/members"]: (r) => {
      const { user, name, action } = write(r);
      if (reject) {
        reject = false;
        return failure(r, 404, "not_found");
      }
      const team = data.teams.find((t) => t.name === name)!;
      team.members =
        action === "add" ? [...team.members, user] : team.members.filter((m) => m !== user);
      return r.fulfill({ json: identity.ack });
    },
    [repo + "/requests/decision"]: (r) => {
      const { user, decision } = write(r);
      data.requests = data.requests.filter((item) => item.user !== user);
      if (decision === "approve") data.members.push({ user, role: "reader" });
      return r.fulfill({ json: identity.ack });
    },
  });
  await expect(page.getByText(/Also via maintainers \(writer\)/)).toBeVisible();
  await expect(page.getByText(/Operator/)).toBeVisible();
  await capture(page, "settings");
  await page.setViewportSize({ width: 320, height: 780 });
  await capture(page, "settings-phone");
  await page.getByText("Older").click();
  await expect(page.getByText(/<button>Grant/)).toBeVisible();
  await expect(page.getByRole("button", { name: "Grant" })).toHaveCount(0);
  await page.getByText("Next page").click();
  await expect(page.getByText("zoe · writer")).toBeVisible();
  await expect(page).toHaveURL(settings + "?before=1&after=alex");
  await page.getByText("First page").click();
  await page.getByText("Newest").click();
  await page.getByLabel("Approve jules").click();
  await expect(page.getByText("jules · reader")).toBeVisible();
  await expect(page.getByText("No pending requests.")).toBeVisible();
  await page.getByLabel("Remove direct access for alex").click();
  await expect(page.getByText(/Team grants will remain/)).toBeVisible();
  await expect(page.getByText("Cancel")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(page.getByLabel("Remove direct access for alex")).toBeFocused();
  expect(requests).toHaveLength(1);
  await page.getByLabel("Remove direct access for alex").click();
  await page.getByText("Confirm removal").click();
  await expect(page.getByText("No pending requests.")).toBeVisible();
  await expect(page.getByLabel("Remove direct access for alex")).toHaveCount(0);
  await expect(page.getByLabel("Remove alex from maintainers")).toBeVisible();
  await page.getByLabel("Username", { exact: true }).fill("river");
  await page.getByLabel("Direct role").selectOption("writer");
  await page.getByText("Set access").click();
  await expect(page.getByText("river · writer")).toBeVisible();
  await page.getByLabel("Team name").fill("triage");
  await page.getByText("Save team").click();
  await expect(page.getByText("triage · reader")).toBeVisible();
  const name = page.getByLabel("Username for triage");
  await name.fill("alex");
  await name.press("Enter");
  await expect(page.getByRole("alert")).toContainText("not_found");
  await expect(name).toHaveValue("alex");
  await name.press("Enter");
  await page.getByLabel("Remove alex from triage").click();
  await page.getByText("Confirm removal").click();
  await expect(page.getByText("No members yet.")).toBeVisible();
  await page.getByLabel("Make team triage writer").click();
  await expect(page.getByText("triage · writer")).toBeVisible();
  await page.getByLabel("Remove team triage").click();
  await page.getByText("Confirm removal").click();
  await expect(page.getByLabel("Remove team triage")).toHaveCount(0);
  await fits(page);
  expect(requests.map(({ request_id, ...fields }) => fields)).toEqual([
    { user: "jules", decision: "approve" },
    { user: "alex", role: "none" },
    { user: "river", role: "writer" },
    { name: "triage", role: "reader" },
    { name: "triage", user: "alex", action: "add" },
    { name: "triage", user: "alex", action: "add" },
    { name: "triage", user: "alex", action: "remove" },
    { name: "triage", role: "writer" },
    { name: "triage", role: "none" },
  ]);
  expect(new Set(requests.map((r) => r.request_id)).size).toBe(requests.length);
});

test("owner denial hides private access and audit data on a readable repository", async ({
  page,
}) => {
  let rejected = false;
  await open(page, settings, {
    [repo]: (r) =>
      r.fulfill({ json: rejected ? identity.downgraded_write_token : identity.private }),
    [access]: (r) => r.fulfill({ json: identity.access }),
    [audit]: (r) => r.fulfill({ json: identity.audit }),
    [repo + "/requests/decision"]: (r) => {
      expect(r.request().postDataJSON()).toMatchObject({ user: "jules", decision: "deny" });
      rejected = true;
      return failure(r, 403, "forbidden");
    },
  });
  await expect(page.getByText(/Operator/)).toBeVisible();
  await page.getByLabel("Deny jules").click();
  await expect(page.getByText(/Only the owner/)).toBeVisible();
  await expect(page.getByText(/Operator|maintainers/)).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Settings" })).toHaveCount(0);
});
