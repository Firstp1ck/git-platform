import { expect, test } from "bun:test";
import sample from "../../../docs/fixtures/tooling.json";
import { repo } from "../../src/api";
import { checkoutCommand, gitRemote } from "../../src/checkout";
import { returnTarget, signIn } from "../../src/routes";

test("gp commands pin one origin and only numeric identifiers determine the new directory", () => {
  expect(checkoutCommand(sample.status.origin, sample.clone.id, false)).toBe(
    "env -u GIT_PLATFORM_HTTPS_ORIGIN GIT_PLATFORM_URL='http://127.0.0.1:8000' python3.13 cli/gp.py repo clone '7' './repo-7'",
  );
  expect(checkoutCommand("https://git.example.org:8443", 7, true, 42)).toBe(
    "env -u GIT_PLATFORM_URL GIT_PLATFORM_HTTPS_ORIGIN='https://git.example.org:8443' python3.13 cli/gp.py --anonymous pr checkout '7' '42' './repo-7-pr-42'",
  );
  expect(checkoutCommand("http://127.0.0.1", 1, false)).toContain("http://127.0.0.1:80'");
  for (const origin of [
    "http://localhost",
    "https://user@git.example.org",
    "https://git.example.org'; printf bad",
  ]) {
    expect(checkoutCommand(origin, 1, false)).toBeUndefined();
    expect(checkoutCommand(origin, 1, true, 2)).toBeUndefined();
  }
  for (const n of [0, -1, 1.1, NaN, Number.MAX_SAFE_INTEGER + 1]) {
    expect(checkoutCommand(sample.status.origin, n, false)).toBeUndefined();
    expect(checkoutCommand(sample.status.origin, 7, true, n)).toBeUndefined();
  }
});

test("gp links round trip through sign-in while unsafe return targets fall back to home", () => {
  for (const link of [sample.push.new_pull, sample.browse.url, sample.blob_link.url]) {
    const url = new URL(link);
    expect(returnTarget(new URL(signIn(url), url).search)).toBe(url.pathname + url.search);
  }
  for (const next of [
    "//other.example/repos/7",
    "/repos/7/pulls/0",
    "/repos/7%2F..%2Flogin",
    "/repos/7/../login",
    "/repos/7\\other",
  ]) {
    expect(returnTarget("?" + new URLSearchParams({ next }))).toBe("/");
  }
});

test("ordinary Git commands require the repository path and the exact page origin", () => {
  const record = repo.parse(sample.doctor.repo);
  const origin = sample.status.origin;
  const path = "/git/lab/relay.git";
  expect(gitRemote(origin, record)).toBe(record.clone_url);
  expect(
    gitRemote("http://127.0.0.1", { ...record, clone_url: "http://127.0.0.1:80" + path }),
  ).toBe("http://127.0.0.1:80" + path);
  for (const clone_url of [
    "http://127.0.0.1" + path,
    "http://127.0.0.1:8001" + path,
    "http://lab@127.0.0.1:8000" + path,
    origin + "/git/lab/other.git",
    origin + path + "; echo invalid",
  ])
    expect(gitRemote(origin, { ...record, clone_url })).toBeUndefined();
});
