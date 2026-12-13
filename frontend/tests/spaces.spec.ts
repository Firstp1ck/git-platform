import { test, expect, type Route, type Page } from "@playwright/test";
import sample from "../../wiki/fixtures/spaces.json" with { type: "json" };
import ordinary from "../../wiki/fixtures/responses.json" with { type: "json" };
import { open, repo, failure, capture, fits } from "./fixtures";

const list = repo + "/spaces",
  space = list + "/" + sample.detail.id,
  files = space + "/files",
  pulls = space + "/pulls",
  pull = pulls + "/1",
  settings = repo + "/settings?tab=access";
const project = {
  ...ordinary.repo,
  visibility: "public",
  owner: "alice",
  name: "garden",
  clone_url: "http://127.0.0.1:8000/git/alice/garden.git",
};
const send = (json: unknown) => (r: Route) => r.fulfill({ json });
const privateBranches = {
  items: [
    { name: "main", oid: sample.pull.base_oid },
    { name: "candidate", oid: sample.pull.head_oid },
  ],
};
const preview = repo + "/space-preview",
  confirm = repo + "/space-confirm";
const handlers = {
  "/session": send({ ...ordinary.session, user: "alice" }),
  [repo]: send(project),
  [repo + "/mode"]: send(sample.mode),
  [list]: send(sample.spaces),
  [space]: send(sample.detail),
  [files]: send({ items: [sample.file] }),
  [pulls]: send(sample.pulls),
  [pull]: send(sample.pull),
  [space + "/branches"]: send(privateBranches),
  [space + "/tree"]: send({ ...ordinary.tree, oid: sample.pull.base_oid }),
  [space + "/blob"]: send({ ...ordinary.blob, oid: sample.pull.base_oid }),
  [preview]: (r: Route) => {
    const { action, space } = r.request().postDataJSON();
    return send({
      ...sample.preview,
      action,
      space: space || null,
      details: ["Literal <b>text</b> · reviewed by alice."],
      expires_at: new Date(Date.now() + 600000).toISOString(),
    })(r);
  },
  [confirm]: send(sample.confirmed),
};
const btn = (page: Page, name: string) => page.getByRole("button", { name, exact: true });
const link = (page: Page, name: string) => page.getByRole("link", { name, exact: true });

test("keyboard creation retries the exact Hybrid request and never downgrades", async ({
  page,
}) => {
  const writes: unknown[] = [];
  await open(page, "/new", {
    ...handlers,
    "/repositories": (r) => {
      writes.push(r.request().postDataJSON());
      return writes.length === 1 ? r.abort() : send({ id: 7 })(r);
    },
  });
  await page.getByLabel("Repository name").fill("garden");
  const first = page.getByRole("radio", { name: "Private" });
  await expect(first).toBeChecked();
  await first.focus();
  await page.keyboard.press("ArrowRight");
  await expect(page.getByRole("radio", { name: "Hybrid" })).toBeChecked();
  await capture(page, "spaces-create");
  await btn(page, "Create repository").click();
  await btn(page, "Retry original creation").click();
  await expect(link(page, "Spaces")).toBeVisible();
  expect(writes[0]).toEqual({ name: "garden", mode: "hybrid", request_id: expect.any(String) });
  expect(writes[1]).toEqual(writes[0]);
});
test("Hybrid owner reviews every sealed space and typed destination", async ({ page }) => {
  const other = { ...sample.spaces.items[0]!, id: "1".repeat(32), name: "Finance" };
  let input;
  await open(page, settings, {
    ...handlers,
    [list]: send({ items: [...sample.spaces.items, other] }),
    [preview]: (r) => {
      input = r.request().postDataJSON();
      return handlers[preview]!(r);
    },
  });
  await page.getByRole("radio", { name: "Public" }).check();
  await page.getByLabel("Confirm repository name").fill("alice/garden");
  await expect(btn(page, "Preview mode change")).toBeDisabled();
  await page.getByLabel(/Seal all listed/).check();
  await btn(page, "Preview mode change").click();
  await expect(btn(page, "Confirm mode change")).toBeVisible();
  expect(input).toEqual({
    action: "mode",
    space: "",
    input: JSON.stringify({
      mode: "public",
      name: "alice/garden",
      seal: other.id + "," + sample.detail.id,
    }),
  });
  await page.keyboard.press("Escape");
  await expect(btn(page, "Preview mode change")).toBeFocused();
  await expect(page.getByLabel("Confirm repository name")).toHaveValue("alice/garden");
});
test("private files and comments stay on private routes at phone size, with exact retries", async ({
  page,
}) => {
  const pr = structuredClone(sample.pull);
  const writes: Record<string, string>[] = [];
  await page.emulateMedia({ reducedMotion: "reduce" });
  await open(page, list, {
    ...handlers,
    [pull]: send(pr),
    [pull + "/actions"]: (r) => {
      const body = r.request().postDataJSON();
      writes.push(body);
      if (writes.length === 1) return r.abort();
      pr.comments.push({ ...pr.comments[0]!, id: 2, body: body.body, action: body.action });
      return send({ ok: true })(r);
    },
  });
  await page
    .getByRole("link", { name: /Release/ })
    .first()
    .click();
  await expect(page.getByText("build.bin", { exact: true })).toBeVisible();
  await capture(page, "spaces-files");
  await page.setViewportSize({ width: 320, height: 820 });
  await capture(page, "spaces-files-phone");
  await link(page, "Pull requests").click();
  await page.getByText("Guide", { exact: true }).click();
  const comment = page.getByRole("textbox", { name: "Comment", exact: true });
  await comment.fill("Private reply");
  await btn(page, "Post comment").click();
  await expect(comment).toBeDisabled();
  await btn(page, "Retry original action").click();
  await expect(page.getByText("Private reply", { exact: true })).toBeVisible();
  await capture(page, "spaces-review-phone");
  expect(writes[0]).toEqual({
    request_id: expect.any(String),
    action: "comment",
    body: "Private reply",
    base_oid: pr.base_oid,
    head_oid: pr.head_oid,
    version: "5",
    generation: "1",
  });
  expect(writes[1]).toEqual(writes[0]);
  expect(
    await page.evaluate(() => JSON.stringify([location.href, localStorage, sessionStorage])),
  ).not.toMatch(/build.bin|Guide|Private reply/);
});
test("team disclosure is inert, cancellable and confirms only the reviewed digest", async ({
  page,
}) => {
  const previews: Record<string, string>[] = [];
  const confirmations: unknown[] = [];
  await open(page, space + "/access", {
    ...handlers,
    [preview]: (r) => {
      previews.push(r.request().postDataJSON());
      return handlers[preview]!(r);
    },
    [confirm]: (r) => {
      confirmations.push(r.request().postDataJSON());
      return confirmations.length === 1 ? r.abort() : handlers[confirm]!(r);
    },
  });
  await page.getByLabel("Invite by").selectOption("team");
  await page.getByLabel("Space role").selectOption("reviewer");
  await page.getByLabel("Team name").fill("release");
  await btn(page, "Preview invitation").click();
  await expect(page.getByText(/Literal <b>text/)).toBeVisible();
  await expect(page.getByText(/alice, ben, eve/)).toBeVisible();
  await btn(page, "Cancel").click();
  await expect(page.getByLabel("Team name")).toHaveValue("release");
  await btn(page, "Preview invitation").click();
  await btn(page, "Confirm invitation").click();
  await btn(page, "Retry original confirmation").click();
  await expect(page.getByText(/Confirmed invitation/)).toBeVisible();
  expect(JSON.parse(previews[0]!.input!)).toEqual({ user: "", team: "release", role: "reviewer" });
  expect(confirmations[0]).toEqual({
    request_id: expect.any(String),
    plan: sample.preview.plan,
    sha256: sample.preview.sha256,
  });
  expect(confirmations[1]).toEqual(confirmations[0]);
});
test("private token issuance verifies origin, clears the password and masks host errors", async ({
  page,
}) => {
  const token = "spc_" + "x".repeat(43);
  let attempts = 0;
  await open(page, space + "/code", {
    ...handlers,
    [space + "/tokens"]: (r) => {
      const body = r.request().postDataJSON();
      expect(body).toEqual({
        password: "fixture-only",
        scope: "write",
        version: "5",
        issuance_id: expect.any(String),
      });
      if (!attempts++)
        return r.fulfill({
          status: 400,
          json: { code: "invalid_password", detail: "fixture-only" },
        });
      return send({ ...sample.detail.tokens[0], issuance_id: body.issuance_id, token })(r);
    },
  });
  await expect(page.getByText(/git clone -c credential.useHttpPath=true/)).toContainText(
    sample.detail.clone_url,
  );
  await page.getByLabel("Git access").selectOption("write");
  await page.getByLabel(/I accept the readers/).check();
  const password = page.getByLabel("Current password");
  await password.fill("fixture-only");
  await btn(page, "Issue space token").click();
  await expect(page.getByRole("alert")).toHaveText("Check your current password.");
  await expect(password).toHaveValue("");
  await password.fill("fixture-only");
  await btn(page, "Issue space token").click();
  await expect(page.getByText(token)).toBeVisible();
  await btn(page, "I’ve saved it").click();
  await expect(page.getByText(token)).toHaveCount(0);
  expect(
    await page.evaluate(() => JSON.stringify([location.href, localStorage, sessionStorage])),
  ).not.toMatch(/fixture-only|spc_/);
});
test("verified bytes are revoked on withdrawal, and a refused private action clears the entire view", async ({
  page,
}) => {
  let revoked = 0;
  await page.exposeFunction("noteRevocation", () => revoked++);
  await page.addInitScript(() => {
    const revoke = URL.revokeObjectURL;
    URL.revokeObjectURL = (url) => {
      revoke(url);
      (window as unknown as { noteRevocation: () => void }).noteRevocation();
    };
  });
  await open(page, space, {
    ...handlers,
    [files + "/1/content"]: (r) =>
      r.fulfill({
        body: Buffer.from("abc"),
        headers: {
          "Content-Length": "3",
          "X-Content-SHA256": sample.file.sha256,
          "Content-Type": "application/octet-stream",
        },
      }),
    [files + "/1"]: send(sample.file),
    [files + "/1/withdraw"]: (r) => failure(r, 404, "not_found"),
  });
  await btn(page, "Verify download").click();
  await expect(link(page, "Download build.bin")).toHaveAttribute("href", /^blob:/);
  await btn(page, "Withdraw").click();
  await btn(page, "Confirm withdrawal").click();
  await expect(page.getByText(/Private content cleared/)).toBeVisible();
  await expect(page.getByText(/Release|build.bin|Rejected/)).toHaveCount(0);
  await expect.poll(() => revoked).toBe(1);
});
test("upload replays exact octets and receipt metadata and handles a withdrawn download", async ({
  page,
}) => {
  const headers: string[] = [];
  await open(page, space, {
    ...handlers,
    [files]: (r) => {
      if (r.request().method() === "GET")
        return send({ items: headers.length ? [sample.file] : [] })(r);
      const metadata = r.request().headers()["x-upload-metadata"]!;
      headers.push(metadata);
      expect(r.request().postDataBuffer()?.toString()).toBe("abc");
      return headers.length === 1 ? r.abort() : send({ id: 1 })(r);
    },
    [files + "/1/content"]: (r) => failure(r, 410, "file_removed"),
  });
  await page.getByLabel("Choose a file").setInputFiles({
    name: "build.bin",
    mimeType: "application/octet-stream",
    buffer: Buffer.from("abc"),
  });
  await btn(page, "Upload privately").click();
  await btn(page, "Retry original submission").click();
  await expect(page.getByText("Saved private file #1.")).toBeVisible();
  expect(headers[0]).toBe(headers[1]);
  expect(JSON.parse(Buffer.from(headers[0]!, "base64url").toString())).toEqual({
    version: "5",
    size: "3",
    filename: "build.bin",
    sha256: sample.file.sha256,
    request_id: expect.any(String),
  });
  await btn(page, "Verify download").click();
  await expect(page.getByText(/withdrawn/)).toBeVisible();
  await expect(page.getByText(/Release|build.bin/)).toHaveCount(0);
});
test("space creation leads into a private review bound to both branch tips", async ({ page }) => {
  let created;
  await open(page, list, {
    ...handlers,
    [pulls]: (r) => {
      created = r.request().postDataJSON();
      return send({ number: 1 })(r);
    },
  });
  await page.getByLabel("Space name").fill("Release");
  await page.getByLabel("Start from").selectOption("main");
  await btn(page, "Preview space").click();
  await btn(page, "Confirm space creation").click();
  await expect(page).toHaveURL(space);
  await link(page, "Pull requests").click();
  await link(page, "New private pull request").click();
  await page.getByLabel("Head branch").selectOption("candidate");
  await page.getByLabel("Base branch").selectOption("main");
  await page.getByLabel("Title").fill("Guide");
  await btn(page, "Create private pull request").click();
  await expect(page).toHaveURL(pull);
  expect(created).toEqual({
    head: "candidate",
    base: "main",
    title: "Guide",
    body: "",
    head_oid: sample.pull.head_oid,
    base_oid: sample.pull.base_oid,
    version: "5",
    request_id: expect.any(String),
  });
});
test("rules browse paths on demand and show exact future publish scope at 200 percent", async ({
  page,
}) => {
  let request;
  await open(page, space + "/access", {
    ...handlers,
    [space + "/tree"]: send({ ...ordinary.tree, oid: sample.pull.head_oid }),
    [preview]: (r) => {
      request = r.request().postDataJSON();
      return handlers[preview]!(r);
    },
  });
  await page.getByLabel("Private branch").selectOption("candidate");
  await page.getByLabel("Public base").selectOption("main");
  await btn(page, "Browse private files").click();
  await btn(page, "Include notes.txt").click();
  await page.getByRole("checkbox", { name: "ben" }).check();
  await page.getByLabel("Allow new files").check();
  await capture(page, "spaces-access");
  await page.evaluate(() => {
    document.body.style.zoom = "200%";
  });
  await fits(page);
  await btn(page, "Preview publication rule").click();
  await expect(page.getByText(/Future matching files/)).toBeVisible();
  await capture(page, "spaces-zoom");
  expect(request).toEqual({
    space: sample.detail.id,
    action: "rule",
    input: JSON.stringify({
      branch: "candidate",
      base: "main",
      paths: ["notes.txt"],
      pushers: ["ben"],
      additions: true,
      deletions: false,
    }),
  });
});
test("stale write consent, an interrupted issuance, audit and pending disclosure stay private", async ({
  page,
}) => {
  const detail = structuredClone(sample.detail);
  detail.tokens[0]!.version = 4;
  let revoked = false;
  await open(page, space + "/code", {
    ...handlers,
    [space]: send(detail),
    [space + "/status"]: send({
      items: [{ ...sample.status.items[0], state: "authorized", pull: null }],
    }),
    [space + "/audit"]: send(sample.audit),
    [space + "/tokens"]: (r) => {
      detail.tokens.push({
        ...detail.tokens[0]!,
        id: 8,
        issuance_id: r.request().postDataJSON().issuance_id,
      });
      return r.abort();
    },
    [space + "/tokens/8/revoke"]: (r) => {
      revoked = true;
      detail.tokens.pop();
      return send({ ok: true })(r);
    },
  });
  await btn(page, "Review write consent for #7").click();
  await expect(btn(page, "Confirm write consent")).toBeVisible();
  await btn(page, "Cancel").click();
  await btn(page, "Show status").click();
  await expect(page.getByText(/may already be public/)).toBeVisible();
  await btn(page, "notes.txt").click();
  await expect(page.getByText(ordinary.blob.text)).toBeVisible();
  expect(page.url()).not.toContain("notes.txt");
  await page.getByLabel("Current password").fill("fake-value");
  await btn(page, "Issue space token").click();
  await expect(page.getByText(/Matching issuance/)).toBeVisible();
  await btn(page, "Revoke token #8").click();
  await btn(page, "Confirm revocation").click();
  await expect(page.getByLabel("Current password")).toBeVisible();
  expect(revoked).toBe(true);
  await link(page, "Who has access").click();
  await btn(page, "Show audit").click();
  await expect(page.getByText("Added ben as contributor.")).toBeVisible();
});
test("late private reads cannot restore content after an account change or denial", async ({
  page,
}) => {
  let deny = false;
  let resume!: () => void;
  const delay = new Promise<void>((resolve) => (resume = resolve));
  await open(page, space, {
    ...handlers,
    [space]: (r) => (deny ? failure(r, 404, "not_found") : send(sample.detail)(r)),
    [files]: async (r) => {
      await delay;
      await send({ items: [sample.file] })(r);
    },
  });
  try {
    await expect(page.getByText("Loading private files…")).toBeVisible();
    deny = true;
    await btn(page, "Refresh space").click();
    await expect(page.getByText(/Private content cleared/)).toBeVisible();
  } finally {
    resume();
  }
  await expect(page.getByText(/Release|build.bin|candidate|Rejected/)).toHaveCount(0);
});
test("a changed audience blocks a draft until reviewed and a new account cannot inherit it", async ({
  page,
}) => {
  const detail = structuredClone(sample.detail);
  const account = { ...ordinary.session, user: "alice" };
  let writes = 0;
  await open(page, pull, {
    ...handlers,
    "/session": send(account),
    [space]: (r) => (account.user === "alice" ? send(detail)(r) : failure(r, 404, "not_found")),
    [pull + "/actions"]: (r) => {
      writes++;
      return send({ ok: true })(r);
    },
  });
  await page.getByLabel("Comment").fill("Draft for two");
  detail.version++;
  detail.members.push({ ...detail.members[1]!, user: "eve" });
  await btn(page, "Refresh space").click();
  await expect(btn(page, "Post comment")).toBeDisabled();
  await expect(page.getByText(/Current readers/)).toContainText("eve");
  await btn(page, "Use current readers and rules").click();
  await expect(page.getByLabel("Comment")).toHaveValue("Draft for two");
  await expect(btn(page, "Post comment")).toBeEnabled();
  account.user = "dan";
  await page.evaluate(() => new BroadcastChannel("git-platform-session").postMessage("changed"));
  await expect(page.getByRole("link", { name: "Account for dan" })).toBeVisible();
  await expect(page.getByText(/Guide|Draft for two|Release|Looks good/)).toHaveCount(0);
  await expect(page.getByLabel("Comment")).toHaveCount(0);
  expect(writes).toBe(0);
});
test("an outdated reviewer decision cannot merge a different pair of tips", async ({ page }) => {
  const pr = structuredClone(sample.pull);
  const actions: string[] = [];
  await open(page, pull, {
    ...handlers,
    [pull]: send(pr),
    [pull + "/actions"]: (r) => {
      const payload = r.request().postDataJSON();
      actions.push(payload.action);
      expect(payload).toMatchObject({
        head_oid: pr.head_oid,
        base_oid: pr.base_oid,
        generation: String(pr.generation),
        version: "5",
      });
      if (payload.action === "merge") pr.state = "merged";
      if (payload.action === "approve" || payload.action === "request_changes")
        pr.comments.push({
          ...pr.comments[0]!,
          id: pr.comments.length + 1,
          head_oid: pr.head_oid,
          body: payload.body,
          action: payload.action,
        });
      return send({ ok: true })(r);
    },
  });
  await btn(page, "Merge privately").click();
  pr.head_oid = "4".repeat(40);
  await btn(page, "Refresh space").click();
  await expect(page.getByText("44444444")).toBeVisible();
  await expect(btn(page, "Confirm private merge")).toHaveCount(0);
  await page.getByLabel("Comment").fill("Needs corrections");
  await btn(page, "Request changes").click();
  await expect(page.getByText(/Current reviews request changes/)).toBeVisible();
  await btn(page, "Approve").click();
  await btn(page, "Merge privately").click();
  await btn(page, "Confirm private merge").click();
  await expect(page.getByText(/#1 · merged/)).toBeVisible();
  expect(actions).toEqual(["request_changes", "approve", "merge"]);
});
test("direct public scope and co-maintainers use independent project previews", async ({
  page,
}) => {
  const seen: unknown[] = [];
  await open(page, settings, {
    ...handlers,
    [preview]: (r) => {
      const body = r.request().postDataJSON();
      seen.push({ ...body, input: JSON.parse(body.input) });
      return handlers[preview]!(r);
    },
  });
  await page.getByLabel("Public branches").fill("main\nnotes");
  await page.getByLabel("File paths").fill("README.md\nnotes/");
  await btn(page, "Preview public scope").click();
  await btn(page, "Cancel").click();
  await page.getByLabel("Writer username").fill("dan");
  await btn(page, "Preview delegation").click();
  await btn(page, "Cancel").click();
  await btn(page, "Remove co-maintainer ben").click();
  await btn(page, "Cancel").click();
  expect(seen).toEqual([
    {
      space: "",
      action: "scope",
      input: { branches: ["main", "notes"], paths: ["README.md", "notes/"] },
    },
    { space: "", action: "delegate", input: { user: "dan", enabled: true } },
    { space: "", action: "delegate", input: { user: "ben", enabled: false } },
  ]);
});
test("copy and restore restrict destinations and show only the reviewed action", async ({
  page,
}) => {
  const id = "2".repeat(32);
  const sealed = "3".repeat(32);
  const row = sample.spaces.items[0]!;
  const actions: unknown[] = [];
  await open(page, space, {
    ...handlers,
    [list]: send({
      items: [
        row,
        { ...row, name: "Other", id },
        { ...row, name: "Sealed", id: sealed, sealed: true },
      ],
    }),
    [preview]: (r) => {
      actions.push(r.request().postDataJSON());
      return handlers[preview]!(r);
    },
  });
  await btn(page, "Copy to another space").click();
  await page.getByLabel("Destination space").selectOption(id);
  await expect(page.getByRole("option", { name: "Sealed" })).toHaveCount(0);
  await btn(page, "Preview copy").click();
  await page
    .getByRole("region", { name: "Review change" })
    .getByRole("button", { name: "Cancel" })
    .click();
  await link(page, "Spaces").click();
  await btn(page, "Preview restore").click();
  await expect(btn(page, "Confirm owner-only restore")).toBeVisible();
  expect(actions).toEqual([
    {
      action: "copy",
      input: JSON.stringify({ file_id: "1", destination: id }),
      space: sample.detail.id,
    },
    { action: "restore", space: sealed, input: "{}" },
  ]);
});
test("readers never see write controls, and a denied private view stays separate from the public repository", async ({
  page,
}) => {
  const detail = { ...sample.detail, role: "viewer", tokens: [] };
  await open(page, space, {
    ...handlers,
    [space]: send(detail),
    [pull]: (r) => failure(r, 404, "not_found"),
  });
  await expect(btn(page, "Verify download")).toBeVisible();
  await expect(btn(page, "Upload privately")).toHaveCount(0);
  await expect(btn(page, "Withdraw")).toHaveCount(0);
  await link(page, "Who has access").click();
  await expect(page.getByRole("heading", { name: "Who has access" })).toBeVisible();
  await expect(btn(page, "Preview invitation")).toHaveCount(0);
  await expect(btn(page, "Show audit")).toHaveCount(0);
  await link(page, "Pull requests").click();
  await page.getByText("Guide").click();
  await expect(page.getByText(/Private content cleared/)).toBeVisible();
  await expect(page.getByText(/Guide|Release|candidate|build.bin|Rejected/)).toHaveCount(0);
  await expect(page).toHaveURL(pull);
});
test("a stale or mismatched preview cannot authorize a later policy", async ({ page }) => {
  let mismatch = true;
  const detail = structuredClone(sample.detail);
  await open(page, space + "/access", {
    ...handlers,
    [space]: send(detail),
    [preview]: (r) =>
      mismatch
        ? send({ ...sample.preview, action: "pause", actor: "eve" })(r)
        : handlers[preview]!(r),
  });
  await btn(page, "Preview pause").click();
  await expect(page.getByText(/does not match/)).toBeVisible();
  await expect(btn(page, "Confirm pause")).toHaveCount(0);
  await btn(page, "Back to form").click();
  mismatch = false;
  await btn(page, "Preview pause").click();
  await expect(btn(page, "Confirm pause")).toBeEnabled();
  detail.version++;
  await btn(page, "Refresh space").click();
  await expect(page.getByText(/Access or policy changed/)).toBeVisible();
  await expect(btn(page, "Confirm pause")).toBeDisabled();
  await expect(page.getByText(/Literal/)).toHaveCount(0);
});
test("a private project needs explicit whole-project publication consent, even for Hybrid", async ({
  page,
}) => {
  await open(page, settings, {
    ...handlers,
    [repo]: send({ ...project, visibility: "private" }),
    [repo + "/mode"]: send({ ...sample.mode, mode: "private" }),
  });
  await page.getByRole("radio", { name: "Hybrid" }).check();
  await page.getByLabel("Confirm repository name").fill("alice/garden");
  await expect(btn(page, "Preview mode change")).toBeDisabled();
  await page.getByLabel(/I understand that all ordinary branches/).check();
  await btn(page, "Preview mode change").click();
  await expect(btn(page, "Confirm mode change")).toBeVisible();
});
test("the host can refuse Hybrid setup without creating a public fallback", async ({ page }) => {
  const requests: string[] = [];
  await open(page, "/new", {
    ...handlers,
    "/repositories": (r) => {
      requests.push(r.request().postDataJSON().mode);
      return failure(r, 404, "not_found");
    },
  });
  await page.getByLabel("Repository name").fill("garden");
  await page.getByRole("radio", { name: "Hybrid" }).check();
  await btn(page, "Create repository").click();
  await expect(page.getByRole("alert")).toContainText("does not support");
  await expect(page.getByRole("radio", { name: "Hybrid" })).toBeChecked();
  expect(requests).toEqual(["hybrid"]);
});
test("withdrawal after receiving bytes prevents even a temporary download URL", async ({
  page,
}) => {
  let created = 0;
  await page.exposeFunction("recordDownload", () => created++);
  await page.addInitScript(() => {
    const create = URL.createObjectURL;
    URL.createObjectURL = (value) => {
      (window as unknown as { recordDownload: () => void }).recordDownload();
      return create(value);
    };
  });
  await open(page, space, {
    ...handlers,
    [files + "/1/content"]: (r) =>
      r.fulfill({
        body: Buffer.from("abc"),
        headers: {
          "Content-Length": "3",
          "X-Content-SHA256": sample.file.sha256,
          "Content-Type": "application/octet-stream",
        },
      }),
    [files + "/1"]: send({ ...sample.file, removed_at: "2026-12-13T11:00:05Z" }),
  });
  await btn(page, "Verify download").click();
  await expect(page.getByText(/Private content cleared/)).toBeVisible();
  await expect(page.getByText(/Release|build.bin/)).toHaveCount(0);
  expect(created).toBe(0);
});

test("artifact expiry leaves unrelated private files available", async ({ page }) => {
  const path = space + "/artifacts";
  await open(page, space, {
    ...handlers,
    [path]: send({
      items: [
        {
          ...sample.file,
          filename: "bundle.zip",
          media: "other",
          audience: "space",
          step: "bundle",
          expires_at: new Date(Date.now() + 600000).toISOString(),
        },
      ],
      next: null,
    }),
    [path + "/1/content"]: (r) => failure(r, 410, "artifact_expired"),
  });
  await page.getByText("Private workflow artifacts", { exact: true }).click();
  const card = page.getByRole("region", { name: "Private workflow artifacts" });
  await card.getByRole("button", { name: "Verify download" }).click();
  await expect(card.getByText(/This artifact has expired/)).toBeVisible();
  await expect(page.getByText("build.bin", { exact: true })).toBeVisible();
  await expect(btn(page, "Verify download")).toBeEnabled();
});
