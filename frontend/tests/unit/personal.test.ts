import { expect, test } from "bun:test";
import { returnTarget, signIn } from "../../src/routes";
import sample from "../../../docs/fixtures/personal-discovery.json";
import { editor, feed, libraryPage, pins, queryProblem, recent } from "../../src/library";
import { overview } from "../../src/readme";

test("personal destinations survive sign-in including home search and paging", () => {
  for (const pathname of ["/", "/starred", "/account/pins", "/feed"]) {
    const search = "?q=+a%2Bb%3F+&language=python&page=2";
    expect(returnTarget(signIn({ pathname, search }).slice(6))).toBe(pathname + search);
  }
  expect(signIn({ pathname: "/", search: "" })).toBe("/login");
});

test("accept the shared examples and reject invalid coverage, duplicate pins and broken pages", () => {
  for (const data of [sample.library, sample.python, sample.stars])
    expect<unknown>(libraryPage(1).parse(data)).toEqual(data);
  expect<unknown>(feed.parse(sample.feed)).toEqual(sample.feed);
  expect<unknown>(recent.parse(sample.recent)).toEqual(sample.recent);
  expect<unknown>(pins.parse(sample.guest_pins)).toEqual(sample.guest_pins);
  expect<unknown>(editor.parse(sample.editor)).toEqual(sample.editor);
  expect<unknown>(overview.parse(sample.overview)).toEqual(sample.overview);
  expect<unknown>(overview.parse(sample.skipped)).toEqual(sample.skipped);
  for (const kind of ["binary", "too_large", "unsupported", "unavailable"]) {
    const skipped = { ...sample.skipped, readme: { ...sample.skipped.readme, kind } };
    expect<unknown>(overview.parse(skipped)).toEqual(skipped);
    expect(
      overview.safeParse({ ...skipped, readme: { ...skipped.readme, text: "hidden" } }).success,
    ).toBe(false);
  }
  expect(overview.safeParse({ ...sample.overview, readme: null }).success).toBe(true);
  expect(
    editor.safeParse({ version: 2, items: sample.library.items.map((item) => item.repo) }).success,
  ).toBe(false);
  expect(
    editor.safeParse({ version: 2, items: [...sample.editor.items, ...sample.editor.items] })
      .success,
  ).toBe(false);
  for (const extra of [
    { unknown: -1 },
    { total: false },
    { next: 2 },
    { page: 2 },
    { items: [] },
  ]) {
    expect(libraryPage(1).safeParse({ ...sample.library, ...extra }).success).toBe(false);
  }
  expect(libraryPage(2).safeParse({ ...sample.library, page: 2, items: [] }).success).toBe(true);
});

test("library and cursor grammars stay distinct", () => {
  const query = (q: string, stars = true) => queryProblem(new URLSearchParams(q), stars);
  for (const q of [
    "owner=alex&q=+a%2Bb+",
    "q=all&ownership=others&kind=fork&language=csharp&days=7&role=visitor&visibility=public&min_stars=0&sort=name&page=999999999",
    "role=all&kind=all&visibility=all",
    "min_stars=123456789012345678",
  ])
    expect(query(q, false)).toBeUndefined();
  expect(query("before=123456789012345678")).toBeUndefined();
  expect(query("sort=starred")).toBeUndefined();
  expect(query("sort=starred", false)).toBeTruthy();
  expect(query("before=1", false)).toBeTruthy();
  for (const bad of [
    "q=",
    "q=+",
    "q=%C3%A4",
    "q=" + "a".repeat(130),
    "q=a&q=a",
    "owner=UP",
    "page=01",
    "page=0",
    "page=1234567890",
    "min_stars=01",
    "min_stars=-1",
    "min_stars=1234567890123456789",
    "language=all",
    "days=all",
    "days=1",
    "kind=public",
    "before=0",
    "before=2&sort=name",
    "=bad",
    "unknown=a",
    "__proto__=test",
    "sort=constructor",
  ])
    expect(query(bad)).toBeTruthy();
});
