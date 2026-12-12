import { expect, type Page, type Route } from "@playwright/test";
import discovery from "../../docs/fixtures/discovery.json" with { type: "json" };
import collab from "../../docs/fixtures/collaboration.json" with { type: "json" };
import fixtures from "../../docs/fixtures/responses.json" with { type: "json" };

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
  [pull + "/files"]: fixtures.files,
  [pull + "/patch"]: fixtures.patch,
  [pull + "/issues"]: { items: [] },
  [pull + "/threads"]: { items: [] },
};
type Handler = (route: Route, query: URLSearchParams) => Promise<void>;
export const failure = (route: Route, status: number, code: string) =>
  route.fulfill({ status, json: { code, detail: "Rejected " + code } });
export async function open(page: Page, url: string, handlers: Record<string, Handler> = {}) {
  await page.route("**/*", async (route) => {
    const request = route.request();
    const { origin, pathname, searchParams } = new URL(request.url());
    expect(origin).toBe("http://127.0.0.1:8000");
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
  const fullPage = name !== "anchored-phone";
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
  const outline = name.startsWith("account")
    ? ".discovery-account"
    : name === "explore"
      ? ".filters"
      : name === "fork-phone"
        ? ".social"
        : name.startsWith("settings")
          ? ".security .stack > form.panel"
          : name === "login"
            ? ".signin form > .row"
            : name === "code" || name === "discussion"
              ? "header .frame, .trail, .social, .tabs[aria-label=Workspace], .clone-command"
              : name.startsWith("anchored") || name === "original-match"
                ? '.line-picker, .anchor-note, [aria-label="Original match"]'
                : null;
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
