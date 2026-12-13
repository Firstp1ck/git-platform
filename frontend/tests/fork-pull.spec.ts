import { test, expect, type Route, type Page } from "@playwright/test";
import type { Fork } from "../src/api";
import c from "../../wiki/fixtures/community.json" with { type: "json" };
import f from "../../wiki/fixtures/responses.json" with { type: "json" };
import landing from "../../wiki/fixtures/landing.json" with { type: "json" };
import collab from "../../wiki/fixtures/collaboration.json" with { type: "json" };
import { capture, failure, fits, open, pull, repo, discussion } from "./fixtures";

const send = (json: unknown) => (r: Route) => r.fulfill({ json });
const upstream = {
  ...f.repo,
  visibility: "public",
  role: "visitor",
  can_collaborate: false,
  can_administer: false,
  can_push: false,
};
const list = repo + "/pulls";
const create = list + "/new?fork=1";
const fork = "/repos/12";
const sources = repo + "/fork-sources";
const preview = repo + "/fork-preview";
const visitor = {
  "/session": send({ ...f.session, user: "bob" }),
  [repo]: send(upstream),
  [repo + "/community"]: send(c.community),
  [sources]: send(c.sources),
  [fork + "/branches"]: send(f.branches),
  [preview]: send(c.preview),
  [pull]: send(c.pull),
  [pull + "/review"]: send({
    ...landing.review,
    generation: 1,
    can_manage: false,
    can_report: false,
  }),
};
const button = (page: Page, name: string) => page.getByRole("button", { name, exact: true });
const select = (page: Page, name: string) => page.getByRole("combobox", { name, exact: true });
const consent = (page: Page) =>
  page.getByRole("checkbox", { name: "Publish this commit and all reachable history" });
const uuid = expect.stringMatching(/^[a-f0-9-]{36}$/);
const publish = "Publish revision and open pull request";

test("main into main requires history consent, preserves exact retries and waits for import", async ({
  page,
}) => {
  let pending = true;
  let unavailable = true;
  const attempts: unknown[] = [];
  await open(page, list, {
    ...visitor,
    [preview]: (r, q) => {
      expect(Object.fromEntries(q)).toEqual({ source_id: "12", base: "main", head: "main" });
      return send(c.preview)(r);
    },
    [repo + "/fork-pulls"]: (r) => {
      attempts.push(r.request().postDataJSON());
      return attempts.length === 1 ? r.abort() : send(c.opened)(r);
    },
    [pull]: (r) =>
      unavailable
        ? failure(r, 503, "service_unavailable")
        : send(pending ? { ...c.pull, fork: c.pending_author_fork } : c.pull)(r),
  });
  await page.getByRole("link", { name: "Open from a fork" }).press("Enter");
  await expect(page).toHaveURL(create);
  await expect(select(page, "Source fork")).toHaveValue("12");
  await expect(select(page, "From")).toHaveValue("main");
  await expect(select(page, "Into")).toHaveValue("main");
  await button(page, "Compare branches").press("Enter");
  await expect(page.getByText("README.md")).toBeVisible();
  await expect(page.getByText(/deleted files, merged ancestors/)).toBeVisible();
  await expect(button(page, publish)).toBeDisabled();
  await consent(page).press("Space");
  await page.getByLabel("Title").fill(c.publish.title);
  await expect(consent(page)).not.toBeChecked();
  await page.getByLabel("Description").fill(c.publish.body);
  await consent(page).check();
  await select(page, "Into").selectOption("fix/http");
  await expect(consent(page)).toHaveCount(0);
  await select(page, "Into").selectOption("main");
  await button(page, "Compare branches").click();
  await expect(consent(page)).not.toBeChecked();
  await capture(page, "community-fork");
  await page.setViewportSize({ width: 320, height: 820 });
  await capture(page, "community-fork-mobile");
  await consent(page).press("Space");
  await page.keyboard.press("Tab");
  await page.keyboard.press("Tab");
  await expect(button(page, publish)).toBeFocused();
  await page.keyboard.press("Enter");
  await button(page, "Retry original publication").click();
  await expect(page).toHaveURL(pull);
  await expect(page.getByText(/Publication accepted for PR #42/)).toBeVisible();
  await expect(page.getByText(/Rejected service_unavailable/)).toBeVisible();
  unavailable = false;
  await button(page, "Retry").click();
  await expect(page.getByText(/Import pending/)).toBeVisible();
  await expect(page.getByText("Check out with gp")).toHaveCount(0);
  await expect(button(page, "Update from fork")).toHaveCount(0);
  await expect(page.getByText("Discuss line")).toHaveCount(0);
  expect(attempts).toEqual([{ ...c.publish, request_id: uuid }, attempts[0]]);
  pending = false;
  await button(page, "Refresh comparison").click();
  await expect(button(page, "Update from fork")).toBeEnabled();
  await page.getByText("Check out with gp").click();
  await expect(page.getByText(/pr checkout/)).toContainText("pr checkout '7' '42'");
  await expect(page.locator("body")).not.toContainText("private-copy");
  await fits(page);
});

test("a private fork carries a selected branch, access loss affects only its picker", async ({
  page,
}) => {
  let missing = false;
  await open(page, fork + "?ref=fix%2Fhttp", {
    ...visitor,
    [fork]: send({ ...f.repo, id: 12, name: "private-copy", owner: "bob" }),
    [fork + "/social"]: send({
      stars: 0,
      starred: false,
      source: upstream,
      can_star: false,
      can_fork: false,
    }),
    [fork + "/tree"]: send(f.tree),
    [fork + "/branches"]: (r) =>
      missing ? failure(r, 404, "repository_not_found") : send(f.branches)(r),
  });
  const link = page.getByRole("link", { name: "Propose upstream" });
  await expect(link).toHaveAttribute("href", create);
  await link.click();
  await expect(select(page, "From")).toHaveValue("fix/http");
  await expect(page).toHaveURL(create);
  await page.getByLabel("Title").fill("Keep my draft");
  missing = true;
  await button(page, "Refresh forks and branches").click();
  await expect(page.getByText(/Could not read the fork/)).toBeVisible();
  await expect(page.getByLabel("Title")).toHaveValue("Keep my draft");
  await expect(button(page, "Compare branches")).toBeDisabled();
  missing = false;
  await button(page, "Retry").click();
  await expect(select(page, "From")).toHaveValue("fix/http");
  await expect(button(page, "Compare branches")).toBeEnabled();
});

test("an update uses the reopened generation, invalidates consent, refreshes files and retains drafts for explicit reassignment", async ({
  page,
}) => {
  let updated = false;
  const writes: unknown[] = [];
  const revision = () => ({
    ...f.files.revision,
    head_oid: updated ? c.updated.head_oid : c.opened.head_oid,
  });
  await open(page, pull, {
    ...visitor,
    [pull]: (r) =>
      send({
        ...c.pull,
        fork: updated
          ? {
              ...c.pull.fork,
              head_oid: c.updated.head_oid,
              generation: 3,
              ref: "refs/git-platform/proposals/42/3",
            }
          : { ...c.pull.fork, generation: 2 },
      })(r),
    [pull + "/review"]: (r) =>
      send({
        ...landing.review,
        generation: updated ? 3 : 2,
        revision: revision(),
        can_manage: false,
        can_report: false,
      })(r),
    [pull + "/files"]: (r) => send({ ...f.files, revision: revision() })(r),
    [pull + "/threads"]: send({ items: [collab.created_thread] }),
    [preview]: (r, q) => {
      expect(Object.fromEntries(q)).toEqual({
        source_id: "12",
        base: "main",
        head: "main",
        number: "42",
      });
      return send({ ...c.preview, head_oid: c.updated.head_oid, generation: 2 })(r);
    },
    [pull + "/fork-revisions"]: (r) => {
      writes.push(r.request().postDataJSON());
      if (writes.length === 1) return failure(r, 409, "revision_changed");
      updated = true;
      return writes.length === 2 ? r.abort() : send(c.updated)(r);
    },
  });
  await page.locator(".added .numbers").last().click();
  await page.getByLabel("Thread message").fill("Keep the anchor");
  await page.getByText(/Discussion \(/).click();
  await page.getByLabel("Comment", { exact: true }).fill("See old revision");
  await expect(page.getByText("Attach file")).toHaveCount(0);
  await expect(button(page, "Resolve thread")).toHaveCount(0);
  await button(page, "Update from fork").click();
  await expect(page.getByText(c.updated.head_oid, { exact: true })).toBeVisible();
  await consent(page).check();
  await button(page, "Refresh access").click();
  await expect(consent(page)).not.toBeChecked();
  await consent(page).check();
  await button(page, "Publish revision").click();
  await expect(page.getByText(/Rejected revision_changed/)).toBeVisible();
  await button(page, "Refresh preview").click();
  await expect(consent(page)).not.toBeChecked();
  await page.setViewportSize({ width: 375, height: 820 });
  await capture(page, "community-update");
  await consent(page).check();
  await button(page, "Publish revision").click();
  await button(page, "Retry original publication").click();
  await expect(page.getByText("Published revision · Generation 3")).toBeVisible();
  await expect(page.getByLabel("Comment", { exact: true })).toHaveValue("See old revision");
  await expect(button(page, "Post comment")).toBeDisabled();
  await expect(page.getByText("Outdated")).toBeVisible();
  await button(page, "Use refreshed revision").click();
  await expect(button(page, "Post comment")).toBeEnabled();
  await page.getByText(/Changed files/).click();
  await expect(page.getByLabel("Thread message")).toHaveValue("Keep the anchor");
  await expect(button(page, "Start thread")).toBeDisabled();
  await page.locator(".added .numbers").last().click();
  await expect(button(page, "Start thread")).toBeEnabled();
  expect(writes).toEqual([
    { ...c.update, request_id: uuid },
    { ...c.update, request_id: uuid },
    writes[1],
  ]);
  await fits(page);
});

test("lost update responses allow exact replay while pending and hide private details on denial", async ({
  page,
}) => {
  let fork: Fork = c.pull.fork;
  await open(page, pull, {
    ...visitor,
    [pull]: (r) => send({ ...c.pull, fork })(r),
    [preview]: send({
      ...c.preview,
      generation: 1,
      head_oid: c.updated.head_oid,
      files: ["unpublished.txt"],
    }),
    [pull + "/fork-revisions"]: (r) => r.abort(),
  });
  await button(page, "Update from fork").click();
  await consent(page).check();
  await button(page, "Publish revision").click();
  const retry = button(page, "Retry original publication");
  await expect(retry).toBeEnabled();
  fork = c.pending_author_fork;
  await button(page, "Refresh access").click();
  await expect(page.getByText(/Import pending/)).toBeVisible();
  await expect(retry).toBeEnabled();
  fork = { ...c.guest_fork, can_comment: true };
  await button(page, "Refresh access").click();
  await expect(page.getByText(/Published revision/)).toBeVisible();
  await expect(page.getByText("unpublished.txt")).toHaveCount(0);
  await expect(retry).toHaveCount(0);
  await button(page, "Cancel update").click();
  await expect(button(page, "Update from fork")).toHaveCount(0);
});

test("fork authors can comment and reply only on their PR and lose drafts after denial", async ({
  page,
}) => {
  let allowed = true;
  const writes: unknown[] = [];
  await open(page, discussion, {
    ...visitor,
    [pull]: (r) => send(allowed ? c.pull : { ...c.pull, fork: c.guest_fork })(r),
    [pull + "/comments"]: (r) => {
      writes.push(r.request().postDataJSON());
      return send(f.comment)(r);
    },
    [pull + "/threads"]: send({ items: [collab.created_thread] }),
    [pull + "/threads/5/replies"]: (r) => {
      writes.push(r.request().postDataJSON());
      return send(collab.reply)(r);
    },
  });
  const comment = page.getByLabel("Comment", { exact: true });
  await comment.fill(f.comment.body);
  await button(page, "Post comment").click();
  await expect(page.getByText("Comment posted.")).toBeVisible();
  await button(page, "Reply").click();
  await page.getByLabel("Reply to thread #5").fill(collab.reply.body);
  await button(page, "Post reply").click();
  await expect(page.getByText("Reply posted.")).toBeVisible();
  expect(writes).toEqual([
    {
      base_oid: c.preview.base_oid,
      head_oid: c.preview.head_oid,
      body: f.comment.body,
      request_id: uuid,
    },
    { body: collab.reply.body, request_id: uuid },
  ]);
  await comment.fill("Clear on denial");
  allowed = false;
  await button(page, "Refresh access").click();
  await expect(page.getByText(/Published revision/)).toBeVisible();
  await expect(comment).toHaveCount(0);
  await expect(button(page, "Update from fork")).toHaveCount(0);
  allowed = true;
  await button(page, "Refresh access").click();
  await expect(comment).toHaveValue("");
});

test("member-only runner requirements remain visible without dispatch on fork PRs", async ({
  page,
}) => {
  await open(page, pull + "?tab=merge", {
    [pull]: send({ ...c.pull, fork: { ...c.guest_fork, can_comment: true } }),
    [pull + "/review"]: send({ ...landing.review, generation: 1, blockers: ["checks_required"] }),
    [pull + "/runner-checks"]: send({
      generation: 1,
      revision: landing.review.revision,
      items: [{ name: "unit", workflow_id: 8, enabled: true, status: null, run_id: null }],
    }),
  });
  await expect(page.getByText(/cannot run on a fork revision/)).toBeVisible();
  await expect(page.getByText("unit", { exact: true })).toBeVisible();
  await expect(button(page, "Run")).toHaveCount(0);
  await expect(button(page, "Merge now")).toBeDisabled();
});

test("a new generation with identical tips needs a fresh comparison and explicit review draft assignment", async ({
  page,
}) => {
  let generation = 1;
  await open(page, pull + "?tab=merge", {
    [pull]: (r) => send({ ...c.pull, fork: { ...c.guest_fork, generation, can_comment: true } })(r),
    [pull + "/review"]: (r) => send({ ...landing.reviewer, generation })(r),
    [pull + "/runner-checks"]: (r) =>
      send({ generation, revision: landing.review.revision, items: [] })(r),
  });
  await page.getByLabel("Review message").fill("My decision about the old commit");
  generation = 3;
  await button(page, "Refresh review").click();
  await expect(button(page, "Use draft for this revision")).toBeDisabled();
  await expect(button(page, "Submit decision")).toBeDisabled();
  await button(page, "Refresh comparison").click();
  await button(page, "Use draft for this revision").click();
  await expect(button(page, "Submit decision")).toBeEnabled();
  await expect(page.getByLabel("Review message")).toHaveValue("My decision about the old commit");
});

test("changing source ignores a delayed preview and access denial removes private details", async ({
  page,
}) => {
  let outside = true;
  let finish!: () => void;
  const delay = new Promise<void>((resolve) => {
    finish = resolve;
  });
  await open(page, create, {
    ...visitor,
    [sources]: send({ items: [...c.sources.items, { id: 13, name: "second-copy" }] }),
    ["/repos/13/branches"]: send(f.branches),
    [repo + "/community"]: (r) =>
      send({ ...c.community, outside, can_propose: outside, can_post: outside })(r),
    [preview]: async (r, q) => {
      if (q.get("source_id") === "12") {
        await delay;
        return send(c.preview)(r);
      }
      return send({ ...c.preview, source_id: 13, files: ["new.txt"] })(r);
    },
  });
  await button(page, "Compare branches").click();
  await expect(page.getByText(/Comparing branches/)).toBeVisible();
  await select(page, "Source fork").selectOption("13");
  await button(page, "Compare branches").click();
  await expect(page.getByText("new.txt")).toBeVisible();
  finish();
  await page.getByLabel("Title").fill("Private draft");
  await consent(page).check();
  await expect(page.getByText("README.md")).toHaveCount(0);
  outside = false;
  await button(page, "Refresh access").click();
  await expect(page.getByText(/not accepting fork/)).toBeVisible();
  await expect(page.getByLabel("Title")).toHaveCount(0);
  await expect(consent(page)).toHaveCount(0);
  outside = true;
  await button(page, "Refresh access").click();
  await expect(page.getByLabel("Title")).toHaveValue("");
});

test("guests return to the fork form and a missing fork links to the private fork form", async ({
  page,
}) => {
  let user = false;
  await open(page, create, {
    ...visitor,
    "/session": (r) => send(user ? { ...f.session, user: "bob" } : f.logout)(r),
    [repo + "/community"]: (r) => send(user ? c.community : c.guest)(r),
    [repo + "/social"]: send({
      stars: 0,
      starred: false,
      source: null,
      can_star: true,
      can_fork: true,
    }),
    [sources]: send({ items: [] }),
  });
  await expect(page.getByRole("link", { name: "Sign in to propose a change" })).toHaveAttribute(
    "href",
    "/login?next=" + encodeURIComponent(create),
  );
  user = true;
  await page.reload();
  await page.getByRole("link", { name: "Fork this repository" }).click();
  await expect(page.getByLabel("Fork name")).toHaveValue("relay");
});

test("a confirmed source removal clears the pending publication and private paths", async ({
  page,
}) => {
  let removed = false;
  await open(page, create, {
    ...visitor,
    [sources]: (r) => send(removed ? { items: [{ id: 13, name: "other" }] } : c.sources)(r),
    [fork + "/branches"]: send({ items: [{ name: "internal-draft", oid: c.preview.head_oid }] }),
    [preview]: send({ ...c.preview, head: "internal-draft" }),
    [repo + "/fork-pulls"]: (r) => r.abort(),
  });
  await button(page, "Compare branches").click();
  await page.getByLabel("Title").fill(c.publish.title);
  await consent(page).check();
  await button(page, publish).click();
  await expect(button(page, "Retry original publication")).toBeVisible();
  removed = true;
  await button(page, "Refresh access").click();
  await expect(button(page, "Retry original publication")).toHaveCount(0);
  await expect(page.getByText("README.md")).toHaveCount(0);
  await expect(select(page, "From")).not.toContainText("internal-draft");
  removed = false;
  await button(page, "Refresh access").click();
  await expect(select(page, "Source fork")).toHaveValue("12");
  await expect(button(page, "Retry original publication")).toHaveCount(0);
});
