import { expect, test, type Page, type Route } from "@playwright/test";
import { createHash } from "node:crypto";
import sample from "../../wiki/fixtures/distribution.json" with { type: "json" };
import identity from "../../wiki/fixtures/identity.json" with { type: "json" };
import collab from "../../wiki/fixtures/collaboration.json" with { type: "json" };
import fixtures from "../../wiki/fixtures/responses.json" with { type: "json" };
import { capture, discussion, failure, fits, open, pull, repo } from "./fixtures";

const releases = repo + "/releases";
const packages = repo + "/packages";
const tags = repo + "/tags";
const release = releases + "/8";
const assets = release + "/assets";
const pkg = packages + "/9";
const issue = repo + "/issues/1";
const files = issue + "/attachments";
const tokens = "/account/package-tokens";
const guest = { ...identity.explore.items[0]!, id: 7 };
const upload = {
  name: "build.bin",
  buffer: Buffer.from("abc"),
  mimeType: "application/octet-stream",
};
const fileHeaders = {
  "Content-Type": "application/octet-stream",
  "X-Content-SHA256": sample.asset.sha256,
  "Content-Length": "3",
};
const button = (page: Page, name: string) => page.getByRole("button", { name, exact: true });
const link = (page: Page, name: string) => page.getByRole("link", { name, exact: true });
const mock = (json: unknown) => (r: Route) => r.fulfill({ json });
const phone = { width: 320, height: 780 };
function metadata(r: Route) {
  const req = r.request();
  expect(req.headers()["content-type"]).toBe("application/octet-stream");
  expect(req.postDataBuffer()?.toString()).toBe("abc");
  const header = req.headers()["x-upload-metadata"]!;
  expect(header).toMatch(/^[a-zA-Z0-9_-]+$/);
  const data = JSON.parse(Buffer.from(header, "base64url").toString());
  expect(data).toMatchObject({
    size: "3",
    sha256: sample.asset.sha256,
    request_id: expect.stringMatching(/^[0-9a-f-]{36}$/),
  });
  return data;
}
async function selectFile(page: Page) {
  await page.getByLabel("Choose a file").setInputFiles(upload);
  await expect(page.getByLabel("Filename")).toHaveValue(upload.name);
}

test("exact tags pin the raw object across tree and blob, reject movement, and keep Releases separate", async ({
  page,
}) => {
  let moved = false;
  await open(page, tags, {
    [tags]: mock(sample.tags),
    [repo + "/tag"]: (r, q) => {
      expect(q.get("name")).toBe("build/v1");
      return r.fulfill({
        json: moved ? { ...sample.tag, oid: "d".repeat(40), release_id: null } : sample.tag,
      });
    },
    [repo + "/tag/tree"]: (r, q) => {
      expect(Object.fromEntries(q)).toEqual({
        name: "build/v1",
        oid: sample.tag.oid,
        path: "",
      });
      return r.fulfill({ json: sample.tree });
    },
    [repo + "/tag/blob"]: (r, q) => {
      expect(Object.fromEntries(q)).toEqual({
        name: "build/v1",
        oid: sample.tag.oid,
        path: "notes.txt",
      });
      return r.fulfill({ json: sample.blob });
    },
    [releases]: mock(sample.releases),
    [release]: mock(sample.release),
    [assets]: mock(sample.assets),
  });
  await expect(page.getByText("No commit to browse")).toBeVisible();
  await expect(link(page, "View release")).toHaveAttribute("href", release);
  await capture(page, "distribution-tags");
  await page.getByLabel("Exact tag name").fill("build/v1");
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(tags + "?name=build%2Fv1");
  await expect(page.getByRole("heading", { name: "build/v1" })).toBeVisible();
  await link(page, "Browse source").click();
  await link(page, "notes.txt").click();
  await expect(page.getByRole("region", { name: "Source for notes.txt" })).toContainText("after");
  moved = true;
  await page.goBack();
  await expect(page.getByRole("alert")).toContainText("tag moved");
  await expect(link(page, "notes.txt")).toHaveCount(0);
  await link(page, "Refresh tag").click();
  await expect(link(page, "View release")).toHaveCount(0);
  await expect(link(page, "Browse source")).toHaveAttribute("href", /oid=dddd/);
  await page.setViewportSize(phone);
  const more = button(page, "Tags, More");
  await more.press("Enter");
  await page.keyboard.press("Escape");
  await expect(more).toBeFocused();
  await more.press("Space");
  await link(page, "Releases").press("Enter");
  await link(page, "First build").click();
  await expect(button(page, "Releases, More")).toBeVisible();
  await expect(page.getByText(sample.release.notes)).toBeVisible();
  await expect(page.getByText("build.bin")).toBeVisible();
  await capture(page, "distribution-release-phone");
  await page.setViewportSize({ width: 1280, height: 820 });
  await capture(page, "distribution-release");
});

test("an overflowing tag list still allows exact lookup and ignores stale results", async ({
  page,
}) => {
  let release!: () => void;
  const delayed = new Promise<void>((resolve) => {
    release = resolve;
  });
  await open(page, tags, {
    [tags]: (r) => failure(r, 413, "limit_exceeded"),
    [repo + "/tag"]: async (r, q) => {
      if (q.get("name") === "manual") {
        await delayed;
        return r.fulfill({ json: sample.tags.items[2] });
      }
      return r.fulfill({ json: sample.tag });
    },
  });
  await expect(page.getByRole("alert")).toContainText("exact name");
  const search = page.getByLabel("Exact tag name");
  await search.fill("manual");
  await button(page, "Find tag").click();
  try {
    await expect(page.getByText(/Looking up tag/)).toBeVisible();
    await search.fill(sample.tag.name);
    await button(page, "Find tag").click();
    await expect(link(page, "View release")).toBeVisible();
  } finally {
    release();
  }
  await expect(page.getByRole("heading", { name: sample.tag.name })).toBeVisible();
});

test("releases preserve drafts on revision and audience conflicts, re-confirm, and replay lost receipts exactly", async ({
  page,
}) => {
  const writes: Record<string, string>[] = [];
  let publicRepo = false;
  await open(page, releases + "/new", {
    [repo]: (r) =>
      r.fulfill({
        json: publicRepo ? { ...fixtures.repo, visibility: "public" } : fixtures.repo,
      }),
    [tags]: mock(sample.tags),
    [repo + "/tag"]: mock(sample.tags.items[1]),
    [releases]: (r) => {
      writes.push(r.request().postDataJSON());
      if (writes.length === 1) return failure(r, 409, "revision_changed");
      if (writes.length === 2) {
        publicRepo = true;
        return failure(r, 409, "visibility_changed");
      }
      if (writes.length === 3) return r.abort();
      return r.fulfill({ json: sample.release_receipt });
    },
    [release]: mock(sample.missing_source),
    [assets]: mock(sample.assets),
  });
  await page.getByLabel("Title", { exact: true }).fill("First build");
  await page.getByLabel("Release notes").fill(sample.release.notes);
  await page.getByLabel("Tag name").fill("latest");
  const publish = button(page, "Publish release");
  for (let i = 0; i < 2; i++) {
    await button(page, "Pin source").click();
    await expect(publish).toBeDisabled();
    await page.getByLabel("Confirm private publication").check();
    await publish.click();
    await expect(page.getByRole("alert")).toContainText(
      i ? "visibility_changed" : "revision_changed",
    );
    await expect(page.getByLabel("Release notes")).toHaveValue(sample.release.notes);
  }
  await expect(publish).toBeDisabled();
  await page.getByLabel("Confirm public publication").check();
  await publish.click();
  await expect(page.getByText(/may already have succeeded/)).toBeVisible();
  await expect(page.getByLabel("Tag name")).toBeDisabled();
  await button(page, "Retry original submission").click();
  await expect(page).toHaveURL(release);
  await expect(page.getByText(/tag is missing/)).toBeVisible();
  await expect(link(page, "Browse recorded source")).toHaveCount(0);
  await expect(link(page, "Look up current tag")).toBeVisible();
  expect(writes[1]?.request_id).not.toEqual(writes[2]?.request_id);
  expect(writes[2]).toEqual({ ...writes[3] });
  expect(writes[2]).toMatchObject({
    tag: "latest",
    oid: sample.tag.commit,
    visibility: "public",
    notes: sample.release.notes,
  });
});

test("asset paging, a withdrawn name, uncertain submission and writer loss while still a member", async ({
  page,
}) => {
  let writer = true;
  const posts: unknown[] = [];
  await open(page, release, {
    [repo]: (r) => r.fulfill({ json: writer ? fixtures.repo : identity.downgraded_write_token }),
    [release]: mock(sample.release),
    [assets]: (r, q) => {
      if (r.request().method() === "GET")
        return r.fulfill({
          json: q.has("before")
            ? { items: [sample.withdrawn_asset], next: null }
            : { ...sample.assets, next: 52 },
        });
      posts.push(metadata(r));
      return posts.length === 1 ? failure(r, 409, "publication_exists") : r.abort();
    },
  });
  await link(page, "Older").click();
  await expect(page).toHaveURL(release + "?assetBefore=52");
  await expect(page.getByText("Withdrawn", { exact: true })).toBeVisible();
  await expect(button(page, "Verify download")).toHaveCount(0);
  await selectFile(page);
  await page.getByLabel("Confirm private publication").check();
  await button(page, "Add asset").click();
  await expect(page.getByRole("alert")).toContainText("publication_exists");
  await page.getByLabel("Filename").fill("v2.bin");
  await page.getByLabel("Confirm private publication").check();
  await button(page, "Add asset").click();
  await expect(button(page, "Retry original submission")).toBeVisible();
  writer = false;
  await button(page, "Refresh access").click();
  await expect(button(page, "Retry original submission")).toHaveCount(0);
  await expect(page.getByLabel("Choose a file")).toHaveCount(0);
  writer = true;
  await button(page, "Refresh access").click();
  await expect(button(page, "Add asset")).toBeDisabled();
  await expect(page.getByLabel("Filename")).toHaveCount(0);
  expect(posts[1]).toMatchObject({ visibility: "private", filename: "v2.bin" });
  await link(page, "Newest").click();
  await expect(page).toHaveURL(release);
});

test("generic package pins an exact branch and verifies bytes before download even with a moved source", async ({
  page,
}) => {
  const uploads: unknown[] = [];
  let downloads = 0;
  await open(page, packages, {
    [packages]: (r) => {
      if (r.request().method() === "GET") return r.fulfill({ json: sample.packages });
      uploads.push(metadata(r));
      if (uploads.length === 1) return r.abort();
      return r.fulfill({ json: sample.package_receipt });
    },
    [pkg]: mock(sample.package),
    [repo + "/package"]: (r, q) => {
      expect(Object.fromEntries(q)).toEqual({ name: "relay", version: "1.0.0" });
      return r.fulfill({ json: sample.package });
    },
    [pkg + "/content"]: (r) =>
      r.fulfill({ headers: fileHeaders, body: ++downloads === 1 ? "bad" : "abc" }),
    [repo + "/branches"]: (r) => failure(r, 413, "limit_exceeded"),
    [repo + "/tree"]: (r) => failure(r, 400, "invalid_input"),
    [repo + "/branch"]: (r, q) => {
      expect(Object.fromEntries(q)).toEqual({ name: "fix/http" });
      return r.fulfill({ json: sample.branch });
    },
  });
  await page.getByLabel("Package name").fill("relay");
  await page.getByLabel("Version").fill("1.0.0");
  await button(page, "Find package").click();
  await expect(page.getByRole("status").filter({ hasText: "Exact match" })).toContainText("1.0.0");
  await link(page, "New package").click();
  await expect(page.getByRole("heading", { name: "New package" })).toBeVisible();
  await page.getByLabel("Package name").fill("relay");
  await page.getByLabel("Version").fill("1.0.0");
  await page.getByLabel("Branch name").fill("fix/http");
  await button(page, "Pin source").click();
  await selectFile(page);
  await page.getByLabel("Confirm private publication").check();
  await capture(page, "distribution-publish");
  await page.setViewportSize(phone);
  await capture(page, "distribution-publish-phone");
  await button(page, "Publish package").click();
  await button(page, "Retry original submission").click();
  await expect(page).toHaveURL(pkg);
  expect(uploads[0]).toEqual(uploads[1]);
  expect(uploads[0]).toEqual({ ...sample.package_upload, request_id: expect.any(String) });
  await expect(page.getByText(/branch moved/)).toBeVisible();
  await expect(page.getByText(/File #53/)).toBeVisible();
  expect(downloads).toBe(0);
  await button(page, "Verify download").click();
  await expect(page.getByRole("alert")).toContainText("does not match");
  await expect(page.locator("a[download]")).toHaveCount(0);
  await button(page, "Retry download").click();
  const save = link(page, "Download build.bin");
  await expect(save).toHaveAttribute("href", /^blob:/);
  const file = page.waitForEvent("download");
  await save.click();
  expect((await file).suggestedFilename()).toBe("build.bin");
  await button(page, "Dismiss").click();
  await expect(page.locator("a[download]")).toHaveCount(0);
  await fits(page);
});

test("pasted issue file keeps its original bytes through refresh, replay and unrelated comment edits", async ({
  page,
}) => {
  let state = "writer";
  const posts: unknown[] = [];
  let release!: () => void;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  await open(page, issue, {
    [repo]: async (r) => {
      if (state === "checking") {
        await gate;
        return failure(r, 503, "service_unavailable");
      }
      return r.fulfill({
        json: state === "writer" ? fixtures.repo : identity.downgraded_write_token,
      });
    },
    [files]: (r) => {
      if (r.request().method() === "GET")
        return r.fulfill({
          json: posts.length > 1 ? sample.issue_attachments : { items: [], next: null },
        });
      posts.push(metadata(r));
      return posts.length === 1 ? r.abort() : r.fulfill({ json: { id: 49 } });
    },
  });
  const comment = page.getByLabel("Comment", { exact: true });
  await comment.fill("My unsaved response");
  await page.getByLabel("Attach to").selectOption("Issue comment #1");
  await page.getByLabel("Choose a file").evaluate((el) => {
    const data = new DataTransfer();
    data.items.add(new File(["abc"], "bad?.bin"));
    el.dispatchEvent(
      new ClipboardEvent("paste", { bubbles: true, cancelable: true, clipboardData: data }),
    );
  });
  await expect(button(page, "Attach file")).toBeDisabled();
  await page.getByLabel("Filename").fill("build.bin");
  await button(page, "Attach file").click();
  const retry = button(page, "Retry original submission");
  await expect(retry).toBeVisible();
  await expect(page.getByLabel("Filename")).toBeDisabled();
  state = "checking";
  await button(page, "Refresh access").click();
  try {
    await expect(retry).toBeDisabled();
    await expect(comment).toHaveValue("My unsaved response");
  } finally {
    release();
  }
  await expect(page.getByText(/Could not refresh permissions/)).toBeVisible();
  state = "reader";
  await button(page, "Retry").click();
  await expect(retry).toBeEnabled();
  await expect(page.getByLabel("Attach to")).toHaveValue("Issue comment #1");
  await retry.click();
  await expect(page.getByText("File #49 saved.")).toBeVisible();
  await expect(comment).toHaveValue("My unsaved response");
  await expect(page.getByText("build.bin")).toBeVisible();
  expect(posts[0]).toEqual(posts[1]);
  expect(posts[0]).toMatchObject({
    filename: "build.bin",
    target: "issue_comment",
    target_id: "1",
  });
  await capture(page, "distribution-attachment");
  await page.setViewportSize(phone);
  await capture(page, "distribution-attachment-phone");
});

test("historical PR files belong to saved replies and survive tab changes without a new comment", async ({
  page,
}) => {
  const posts: unknown[] = [];
  await open(page, discussion, {
    [pull + "/threads"]: mock(collab.threads),
    [pull + "/files"]: (r) => failure(r, 409, "comparison_unavailable"),
    [pull + "/attachments"]: (r) => {
      if (r.request().method() === "GET") return r.fulfill({ json: sample.attachments });
      posts.push(metadata(r));
      return r.fulfill({ json: sample.attachment_receipt });
    },
  });
  await page.getByLabel("Attach to").selectOption("Reply #9");
  await selectFile(page);
  await page.getByRole("link", { name: /Changed files/ }).click();
  await page.getByRole("link", { name: /^Discussion \(/ }).click();
  await expect(page.getByLabel("Filename")).toHaveValue("build.bin");
  await link(page, "Issues").click();
  await button(page, "Stay").click();
  await button(page, "Attach file").click();
  await expect(page.getByText("File #51 saved.")).toBeVisible();
  expect(posts).toEqual([{ ...sample.upload, request_id: expect.any(String) }]);
});

test("verified media is on demand, revoked on dismissal and access loss, and never saved after withdrawal", async ({
  page,
}) => {
  const body = Buffer.from(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
    "base64",
  );
  const sha256 = createHash("sha256").update(body).digest("hex");
  const png = {
    ...sample.issue_attachments.items[0],
    size: body.length,
    sha256,
    media: "png",
    filename: "capture.png",
  };
  let reads = 0;
  let member = true;
  await open(page, issue, {
    [repo]: (r) => r.fulfill({ json: member ? fixtures.repo : guest }),
    [files]: mock({ items: [png], next: null }),
    [files + "/49/content"]: (r) =>
      ++reads === 3
        ? failure(r, 410, "file_removed")
        : r.fulfill({
            body,
            headers: {
              ...fileHeaders,
              "Content-Length": String(body.length),
              "X-Content-SHA256": sha256,
            },
          }),
  });
  const preview = button(page, "Preview and verify");
  await expect(preview).toBeVisible();
  expect(reads).toBe(0);
  const img = page.getByRole("img", { name: "capture.png" });
  async function read() {
    await preview.click();
    await expect(img).toHaveAttribute("src", /^blob:/);
    return (await img.getAttribute("src"))!;
  }
  async function revoked(url: string) {
    await expect
      .poll(() =>
        page.evaluate(
          async (url) =>
            fetch(url).then(
              () => false,
              () => true,
            ),
          url,
        ),
      )
      .toBe(true);
  }
  const first = await read();
  await button(page, "Dismiss").click();
  await revoked(first);
  const second = await read();
  member = false;
  await button(page, "Refresh access").click();
  await expect(preview).toHaveCount(0);
  await revoked(second);
  member = true;
  await button(page, "Refresh access").click();
  await preview.click();
  await expect(page.getByText(/operator withdrew/)).toBeVisible();
  await expect(preview).toHaveCount(0);
  await expect(page.locator("a[download]")).toHaveCount(0);
  await expect(page.getByText(sha256)).toBeVisible();
});

test("public readers never request attachments and older endpoints do not block issue or Account", async ({
  page,
}) => {
  let reads = 0;
  let user = false;
  await open(page, issue, {
    "/session": (r) => r.fulfill({ json: user ? fixtures.session : fixtures.logout }),
    [repo]: (r) => r.fulfill({ json: user ? fixtures.repo : guest }),
    [files]: (r) => {
      reads++;
      return failure(r, 404, "not_found");
    },
    [tokens]: (r) => failure(r, 404, "not_found"),
    "/account/tokens": mock(identity.tokens),
  });
  await expect(page.getByText(collab.issue.body)).toBeVisible();
  await expect(page.getByText("Discussion attachments")).toHaveCount(0);
  expect(reads).toBe(0);
  user = true;
  await page.reload();
  await expect(page.getByText(/Attachments are unavailable/)).toBeVisible();
  await page.getByLabel("Comment", { exact: true }).fill("Still usable");
  await page.getByLabel("Comment", { exact: true }).clear();
  await link(page, "Account for lab").click();
  await button(page, "Package tokens").click();
  await expect(page.getByText(/Package tokens are unavailable/)).toBeVisible();
  await button(page, "Repository tokens").click();
  await expect(page.getByText("#1 · account")).toBeVisible();
});

test("Account history keeps token type and both independent cursors", async ({ page }) => {
  await open(page, "/account?before=2&packageBefore=4", {
    [tokens]: mock(sample.package_tokens),
    "/account/tokens": mock(identity.tokens),
  });
  const active = (name: string) =>
    expect(button(page, name)).toHaveAttribute("aria-pressed", "true");
  await active("Package tokens");
  await button(page, "Repository tokens").click();
  await active("Repository tokens");
  await page.reload();
  await active("Repository tokens");
  await page.goBack();
  await active("Package tokens");
  await page.goForward();
  await active("Repository tokens");
  await button(page, "Package tokens").click();
  await link(page, "Newest").click();
  await expect(page).toHaveURL("/account?before=2&tokens=package");
  await page.reload();
  await active("Package tokens");
  await page.goBack();
  await active("Package tokens");
  expect(new URL(page.url()).searchParams.get("packageBefore")).toBe("4");
});

test("dedicated credentials mask reflected errors and recover a lost issuance after membership ends", async ({
  page,
}) => {
  let issuer = "";
  let creates = 0;
  let revokes = 0;
  const secret = "never echo this";
  await open(page, "/account?before=2", {
    "/account/tokens": mock(identity.tokens),
    "/repos": (r) => r.fulfill({ json: creates >= 3 ? { items: [] } : fixtures.repos }),
    [tokens]: (r, q) => {
      if (r.request().method() === "GET")
        return r.fulfill({
          json: q.has("before")
            ? {
                items:
                  revokes === 2 ? [] : [{ ...sample.package_tokens.items[0], issuance_id: issuer }],
                next: null,
              }
            : { items: [sample.package_tokens.items[1]], next: 4 },
        });
      const data = r.request().postDataJSON();
      expect(data.scope).toBe("publish");
      expect(data.repo_id).toBe("7");
      issuer = data.issuance_id;
      if (++creates === 1)
        return r.fulfill({ status: 403, json: { code: "invalid_password", detail: secret } });
      if (creates === 2)
        return r.fulfill({ json: { ...sample.created_package_token, issuance_id: issuer } });
      return r.abort();
    },
    [tokens + "/3/revoke"]: (r) =>
      ++revokes === 1
        ? r.fulfill({ status: 403, json: { code: "invalid_password", detail: secret } })
        : r.fulfill({ json: sample.ack }),
  });
  await button(page, "Package tokens").click();
  await expect(page.getByRole("heading", { name: "New package token" })).toBeVisible();
  const password = page.getByLabel("Current password", { exact: true });
  const submit = button(page, "Create package token");
  await page.getByLabel("Repository", { exact: true }).selectOption("7");
  await page.getByLabel("Scope").selectOption("publish");
  await capture(page, "package-credentials");
  await password.fill(secret);
  await submit.click();
  await expect(page.getByRole("alert")).toContainText("current password");
  await expect(page.locator("body")).not.toContainText(secret);
  await expect(password).toHaveValue("");
  await password.fill(secret);
  await submit.click();
  await expect(page.getByText(sample.created_package_token.token)).toBeVisible();
  await page.goBack();
  await expect(page).toHaveURL("/account?before=2");
  await expect(page.getByRole("heading", { name: "New package token" })).toBeVisible();
  await expect(page.getByText(sample.created_package_token.token)).toBeVisible();
  await page.goForward();
  await expect(page).toHaveURL("/account?before=2&tokens=package");
  await button(page, "I’ve saved it").click();
  await expect(page.getByText(sample.created_package_token.token)).toHaveCount(0);
  await password.fill(secret);
  await submit.click();
  await expect(page.getByRole("alert")).toContainText("unconfirmed");
  await link(page, "Older").click();
  await expect(page).toHaveURL("/account?before=2&tokens=package&packageBefore=4");
  await expect(page.getByText(/Matching issuance/)).toBeVisible();
  await expect(page.getByText("Repository #7")).toBeVisible();
  await button(page, "Revoke package token #3").click();
  await password.fill(secret);
  await button(page, "Confirm revocation").click();
  await expect(page.getByText("Check your current password.")).toBeVisible();
  await expect(page.locator("body")).not.toContainText(secret);
  await password.fill(secret);
  await button(page, "Confirm revocation").click();
  await expect(page.getByText("Package token #3 revoked.")).toBeVisible();
  expect(creates).toBe(3);
});

test("cancelling an in-flight upload retains its bytes and suppresses duplicate submissions", async ({
  page,
}) => {
  const posts: unknown[] = [];
  let resume!: () => void;
  const gate = new Promise<void>((resolve) => {
    resume = resolve;
  });
  await open(page, release, {
    [release]: mock(sample.release),
    [assets]: async (r) => {
      if (r.request().method() === "GET") return r.fulfill({ json: sample.assets });
      posts.push(metadata(r));
      if (posts.length === 1) await gate;
      return r.fulfill({ json: sample.asset_receipt });
    },
  });
  await selectFile(page);
  await page.getByLabel("Confirm private publication").check();
  try {
    await button(page, "Add asset").evaluate((element) => {
      const form = element.closest("form")!;
      form.requestSubmit();
      form.requestSubmit();
    });
    await expect.poll(() => posts.length).toBe(1);
    await button(page, "Stop waiting").click();
    await expect(page.getByText(/may already have succeeded/)).toBeVisible();
    await expect(page.getByLabel("Filename")).toBeDisabled();
  } finally {
    resume();
  }
  await button(page, "Retry original submission").click();
  await expect(page.getByText("File #52 saved.")).toBeVisible();
  expect(posts).toEqual([posts[0], posts[0]]);
});
test("a slow download cannot replace the file on the next page, and inaccessible media has a download fallback", async ({
  page,
}) => {
  let resume!: () => void;
  const gate = new Promise<void>((resolve) => {
    resume = resolve;
  });
  const filename = "a".repeat(116) + ".mp4";
  await page.setViewportSize(phone);
  await page.emulateMedia({ reducedMotion: "reduce" });
  await open(page, release, {
    [repo]: mock(guest),
    "/session": mock(fixtures.logout),
    [release]: mock(sample.release),
    [assets]: (r, q) =>
      r.fulfill({
        json: q.has("before")
          ? { items: [{ ...sample.asset, id: 51, filename, media: "mp4" }], next: null }
          : { ...sample.assets, next: 52 },
      }),
    [assets + "/52/content"]: async (r) => {
      await gate;
      await r.fulfill({ headers: fileHeaders, body: "abc" });
    },
    [assets + "/51/content"]: (r) => r.fulfill({ headers: fileHeaders, body: "abc" }),
  });
  try {
    await button(page, "Verify download").click();
    await expect(page.getByText("Receiving file…")).toBeVisible();
    await link(page, "Older").click();
    await expect(page.getByText(filename)).toBeVisible();
  } finally {
    resume();
  }
  await button(page, "Preview and verify").press("Enter");
  await expect(page.getByText(/Preview unavailable/)).toBeVisible();
  await expect(page.locator("a[download]")).toHaveAttribute("download", filename);
  await expect(page.getByLabel("Choose a file")).toHaveCount(0);
  await fits(page);
});
test("loss of push alone discards the package draft and unresolved attempt", async ({ page }) => {
  let writer = true;
  await open(page, packages + "/new", {
    [repo]: (r) => r.fulfill({ json: writer ? fixtures.repo : identity.downgraded_write_token }),
    [tags]: mock(sample.tags),
    [repo + "/tag"]: mock(sample.tag),
    [packages]: (r) => {
      expect(metadata(r)).toMatchObject({ kind: "tag", ref: sample.tag.name, oid: sample.tag.oid });
      return r.abort();
    },
  });
  await page.getByLabel("Package name").fill("relay");
  await page.getByLabel("Version").fill("2.0");
  await page.getByRole("combobox", { name: "Source type" }).selectOption("tag");
  await page.getByLabel("Tag name").fill(sample.tag.name);
  await button(page, "Pin source").click();
  await selectFile(page);
  await page.getByLabel("Confirm private publication").check();
  await button(page, "Publish package").click();
  await expect(button(page, "Retry original submission")).toBeVisible();
  writer = false;
  await button(page, "Refresh access").click();
  await expect(page.getByRole("alert")).toContainText("Writer access is required");
  await expect(page.getByText(/may already have succeeded/)).toHaveCount(0);
  writer = true;
  await button(page, "Refresh access").click();
  await expect(page.getByLabel("Package name")).toHaveValue("");
  await expect(page.getByLabel("Filename")).toHaveCount(0);
});
test("file transfers stay disabled when browser digest verification is unavailable", async ({
  page,
}) => {
  await page.addInitScript(() => Object.defineProperty(crypto, "subtle", { value: undefined }));
  await open(page, issue, { [files]: mock(sample.issue_attachments) });
  await expect(page.getByText(/File transfers require SHA-256/).first()).toBeVisible();
  await expect(button(page, "Verify download")).toHaveCount(0);
  await expect(page.getByLabel("Choose a file")).toBeDisabled();
  await expect(page.getByLabel("Comment")).toBeEditable();
});

test("cancelling hashing does not send a late file and discussion pagination keeps its target", async ({
  page,
}) => {
  let posts = 0;
  await page.addInitScript(() => {
    const read = File.prototype.arrayBuffer;
    File.prototype.arrayBuffer = async function () {
      await new Promise<void>((resolve) =>
        window.addEventListener("allow-read", () => resolve(), { once: true }),
      );
      return read.call(this);
    };
  });
  await open(page, issue, {
    [files]: (r, q) => {
      if (r.request().method() === "POST") {
        posts++;
        return r.fulfill({ json: { id: 50 } });
      }
      return r.fulfill({
        json:
          q.get("before") === "49"
            ? { items: [], next: null }
            : { ...sample.issue_attachments, next: 49 },
      });
    },
  });
  await page.getByLabel("Attach to").selectOption("Issue comment #1");
  await selectFile(page);
  await link(page, "Older").click();
  await expect(page).toHaveURL(issue + "?before=49");
  await expect(page.getByText("No older files.")).toBeVisible();
  await expect(page.getByLabel("Attach to")).toHaveValue("Issue comment #1");
  await button(page, "Attach file").click();
  await expect(page.getByText("Hashing file…")).toBeVisible();
  await button(page, "Stop waiting").click();
  await expect(page.getByRole("alert")).toContainText("Cancelled before sending");
  await page.evaluate(() => window.dispatchEvent(new Event("allow-read")));
  await link(page, "Newest").click();
  await expect(page.getByText(/File #49/)).toBeVisible();
  await expect(page.getByLabel("Filename")).toHaveValue("build.bin");
  expect(posts).toBe(0);
});

test("members who cannot upload can identify the saved message and its independent uploader", async ({
  page,
}) => {
  await open(page, issue, {
    [repo]: mock(identity.read_token),
    [files]: mock({
      items: [{ ...sample.issue_attachments.items[0], author: "alex" }],
      next: null,
    }),
  });
  const panel = page.getByRole("region", { name: "Discussion attachments" });
  await expect(panel).toContainText("Issue comment #1");
  await expect(panel).toContainText("lab · See the proposed change.");
  const file = panel.getByRole("group", { name: "File #49 · build.bin" });
  await expect(file.getByRole("link", { name: "alex" })).toBeVisible();
  await expect(panel.getByLabel("Choose a file")).toHaveCount(0);
});
