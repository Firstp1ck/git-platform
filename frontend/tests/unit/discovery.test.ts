import { expect, test } from "bun:test";
import sample from "../../../wiki/fixtures/discovery.json";
import { activity, pendingForks } from "../../src/api";
import { matches, profile, project, social, symbols } from "../../src/discovery";
import { readQuery, queryError, resultLink, searchLink, searchParams } from "../../src/code-query";
import { signIn, returnTarget } from "../../src/routes";

test("login returns to discovery routes and rejects a malformed slug, project or origin", () => {
  for (const pathname of [
    "/activity",
    "/starred",
    "/search/code",
    "/people/alex",
    "/r/lab/old-name",
    "/repos/8/projects",
    "/repos/8/projects/15",
    "/repos/8/stargazers",
  ]) {
    const search = "?q=%5E%24&mode=regex&before=9";
    expect(returnTarget(signIn({ pathname, search }).slice(6))).toBe(pathname + search);
  }
  for (const path of [
    "/r/../test",
    "/r/lab//name",
    "//r/lab/name",
    "https://bad/people/alex",
    "x/people/alex",
    "/people/a%2Fb",
    "/repos/7/projects/0",
    "/repos/7/projects/new",
  ]) {
    expect(returnTarget("?next=" + encodeURIComponent(path))).toBe("/");
  }
});

test("social capabilities and definition flags are explicit, failed scans cannot contain hits", () => {
  for (const item of [
    sample.guest_social,
    sample.scoped_social,
    sample.hidden_source,
    sample.public_fork_hidden_source,
    sample.fork_social,
  ])
    expect<unknown>(item).toEqual(social.parse(item));
  expect(social.safeParse({ ...sample.social, can_fork: undefined }).success).toBe(false);
  expect<unknown>(sample.activity).toEqual(activity.parse(sample.activity));
  expect<unknown>(sample.self_profile).toEqual(profile.parse(sample.self_profile));
  expect<unknown>(sample.project_after_replay).toEqual(project.parse(sample.project_after_replay));
  expect<unknown>(sample.pending_forks).toEqual(pendingForks.parse(sample.pending_forks));
  expect<unknown>(sample.regex_page).toEqual(matches.parse(sample.regex_page));
  expect<unknown>(sample.symbols).toEqual(symbols.parse(sample.symbols));
  expect(symbols.safeParse(sample.regex_page).success).toBe(false);
  expect(
    matches.safeParse({
      items: [{ ...sample.regex_tail.items[0], items: sample.regex_page.items[0]!.items }],
      next: null,
    }).success,
  ).toBe(false);
});

test("Code preserves implicit branch, regex, scoped ref and display filters without API leakage", () => {
  for (const search of [
    "q=%5E%24&mode=regex&before=9",
    "q=retry&mode=symbol&repo=8&definitions=1",
    "q=%2B&mode=literal&repo=8&ref=fix%2Fa",
  ]) {
    const query = readQuery(new URLSearchParams(search));
    const code = new URL(
      resultLink(query, 8, "main", "1".repeat(40), "notes.txt", 1),
      "https://example.org",
    );
    const restored = readQuery(code.searchParams, true);
    expect(searchLink(restored)).toBe("/search/code?" + search);
    expect(searchParams(restored, "api").toString()).toBe(search.replace("&definitions=1", ""));
    expect(code.searchParams.has("scopeRef")).toBe(!!query.ref);
  }
  for (const bad of [
    "q=a&mode=symbol&repo=0",
    "q=%24a&mode=symbol",
    "q=x&ref=main",
    "q=x&repo=8&before=9",
    "q=x&mode=other",
  ])
    expect(queryError(readQuery(new URLSearchParams(bad)))).toBeTruthy();
});
