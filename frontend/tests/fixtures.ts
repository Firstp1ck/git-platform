import { expect, type Page, type Route } from "@playwright/test";
import landing from "../../wiki/fixtures/landing.json" with { type: "json" };
import discovery from "../../wiki/fixtures/discovery.json" with { type: "json" };
import collab from "../../wiki/fixtures/collaboration.json" with { type: "json" };
import fixtures from "../../wiki/fixtures/responses.json" with { type: "json" };

export const repo = "/repos/7";
export const pull = repo + "/pulls/42";
export const discussion = pull + "?tab=discussion";
const replies: Record<string, unknown> = {
  "/session": fixtures.session,
  "/people/lab": { ...discovery.self_profile, user: "lab" },
  "/account/forks": { items: [], next: null },
  [repo + "/social"]: discovery.guest_social,
  "/repos": fixtures.repos,
  [repo]: fixtures.repo,
  [repo + "/branches"]: fixtures.branches,
  [repo + "/tree"]: fixtures.tree,
  [repo + "/blob"]: fixtures.blob,
  [repo + "/pulls"]: fixtures.pulls,
  [repo + "/issues"]: collab.issues,
  [repo + "/issues/1"]: collab.issue,
  [repo + "/search"]: collab.search,
  "/notifications": collab.notifications,
  [pull]: fixtures.detail,
  [pull + "/automation"]: { tool: null },
  [repo + "/issues/1/automation"]: { tool: null },
  [pull + "/required_jobs"]: {
    generation: landing.review.generation,
    revision: landing.review.revision,
    items: [],
    queue: null,
  },
  [pull + "/runner-checks"]: {
    generation: landing.review.generation,
    revision: landing.review.revision,
    items: [],
  },
  [repo + "/automation/workflows"]: { items: [] },
  [pull + "/review"]: landing.review,
  [repo + "/merge-policy"]: landing.policies,
  [repo + "/advice-policy"]: { version: 0, available: [], enabled: [] },
  [pull + "/files"]: fixtures.files,
  [pull + "/patch"]: fixtures.patch,
  [pull + "/issues"]: { items: [] },
  [pull + "/attachments"]: { items: [], next: null },
  [repo + "/issues/1/attachments"]: { items: [], next: null },
  [pull + "/threads"]: { items: [] },
};
type Handler = (route: Route, query: URLSearchParams) => Promise<void>;
export const failure = (route: Route, status: number, code: string) =>
  route.fulfill({ status, json: { code, detail: "Rejected " + code } });
export async function open(page: Page, url: string, handlers: Record<string, Handler> = {}) {
  await page.route("**/*", async (route) => {
    const request = route.request();
    const { origin, pathname, searchParams } = new URL(request.url());
    expect(origin).toBe(new URL(url, "http://127.0.0.1:8000").origin);
    if (!pathname.startsWith("/api/")) {
      if (/^\/assets\/[\w.-]+$/.test(pathname)) return route.fulfill({ path: "dist" + pathname });
      return route.fulfill({ path: "dist/index.html" });
    }
    if (request.method() === "POST") {
      expect(request.headers()["x-csrftoken"]).toBe(fixtures.session.csrf);
      expect(request.headers().origin).toBe(origin);
    }
    const path = pathname.slice("/api/v1".length);
    const handler = handlers[path];
    if (handler) return handler(route, searchParams);
    expect(request.method()).toBe("GET");
    // Existing scenarios exercise the previous host's lists and root tree.
    if (
      path === "/themes" ||
      path === "/account/appearance" ||
      /^\/repos\/\d+\/integrations\/extensions$/.test(path) ||
      path.endsWith("/community") ||
      /^\/repos\/\d+\/mode$/.test(path) ||
      path === "/community-inbox" ||
      path === "/library" ||
      path === "/library/stars" ||
      /^\/repos\/\d+\/overview$/.test(path)
    )
      return failure(route, 404, "not_found");
    if (/^\/people\/[^/]+\/pins$/.test(path)) return route.fulfill({ json: { items: [] } });
    expect(replies[path]).toBeDefined();
    await route.fulfill({ json: replies[path] });
  });
  await page.goto(url);
}
export async function fits(page: Page) {
  await page.evaluate(() => document.fonts.ready);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
}
export async function capture(page: Page, name: string) {
  await fits(page);
  if (!process.env.CAPTURE_UI) return;
  const fullPage = name !== "anchored-phone" && name !== "tooling-guest-phone";
  // A resize can leave Chromium's sticky gutters on the previous frame.
  async function paint() {
    if (!fullPage)
      await page.evaluate(
        () =>
          new Promise<void>((resolve) =>
            requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
          ),
      );
  }
  await paint();
  await page.screenshot({ path: "test-results/" + name + ".png", fullPage });
  const outline = captureOutline(name);
  if (!outline) return;
  await page.evaluate((outline) => {
    const frame = document.createElement("style");
    frame.id = "capture-frame";
    frame.textContent = outline + " { outline: 2px solid #ae5300; outline-offset: 3px }";
    document.head.append(frame);
  }, outline);
  await paint();
  await page.screenshot({ path: "test-results/" + name + "-framed.png", fullPage });
  await page.evaluate(() => document.getElementById("capture-frame")?.remove());
}

function captureOutline(name: string) {
  if (name.startsWith("artifacts-")) return "section[aria-label='Private workflow artifacts']";
  if (name.startsWith("appearance-"))
    return ".appearance-slots, .appearance-editor, .appearance-sample";
  if (name.startsWith("theme-")) return ".theme-picker";
  if (name.startsWith("mirrors-"))
    return ".mirrors, .tabs[aria-label='Repository settings'] a[aria-current]";
  if (name.startsWith("spaces-")) return ".space-banner, .space-panel, .mode-picker";
  if (name.startsWith("community-")) return ".community-frame";
  if (name.startsWith("personal-"))
    return ".library-search, .feed-intro, .library-entry:first-child, .pin-order, .pin-picker, .public-pins, .recent, .readme, .tip a";
  if (name.startsWith("tooling-"))
    return ".checkout[open], .form-page .problem, .panel > .notice:has([role=status])";
  if (name.startsWith("advice-")) return ".advice-settings, .review-agents";
  if (name.startsWith("integration-"))
    return ".integrations, .tabs[aria-label='Repository settings']";
  if (name.startsWith("attribution-")) return ".attribution";
  if (name.startsWith("runs-")) return ".automation, .tabs[aria-label=Workspace]";
  if (name.startsWith("automation-")) return ".automation, .tabs[aria-label='Repository settings']";
  if (name.startsWith("runner-")) return ".runner-checks, .review-status, .readiness";
  if (name.startsWith("dispatch-")) return ".dispatch-credentials, .token-kind";
  if (name.startsWith("distribution-"))
    return ".distribution:not(.distribution .distribution), .tabs[aria-label=Workspace]";
  if (name.startsWith("package-credentials")) return ".token-kind, .package-credentials";
  if (name.startsWith("merge-")) return ".review-status, .review-tabs a[aria-current], .merge-tab";
  if (name.startsWith("policy-")) return ".policy";
  if (name.startsWith("lifecycle-")) return ".picker, .project-card .subtle";
  if (name.startsWith("account")) return ".discovery-account";
  if (name === "explore") return ".filters";
  if (name === "fork-phone") return ".social";
  if (name.startsWith("settings")) return ".security .stack > form.panel, .policy";
  if (name === "login") return ".signin form > .row";
  if (name === "code" || name === "discussion")
    return (
      "header .frame, .trail, .social, .tabs[aria-label=Workspace], .clone-command" +
      (name === "discussion" ? ", .review-status, .review-tabs a:last-child" : "")
    );
  if (name.startsWith("anchored") || name === "original-match")
    return '.line-picker, .anchor-note, [aria-label="Original match"]';
  return null;
}
