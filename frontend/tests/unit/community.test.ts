import { test, expect } from "bun:test";
import sample from "../../../wiki/fixtures/community.json";
import { detail } from "../../src/api";
import {
  community,
  topic,
  topics,
  timeline,
  pins,
  preview,
  publication,
  sources,
} from "../../src/community";
import { returnTarget, signIn } from "../../src/routes";

test("community examples parse without dropping publication pins or redaction", () => {
  for (const row of [sample.community, sample.guest])
    expect<unknown>(row).toEqual(community.parse(row));
  for (const row of [sample.topic, sample.hidden, sample.moderated])
    expect<unknown>(row).toEqual(topic.parse(row));
  expect<unknown>(sample.topics).toEqual(topics.parse(sample.topics));
  expect<unknown>(sample.inbox).toEqual(timeline.parse(sample.inbox));
  expect(sample.sources).toEqual(sources.parse(sample.sources));
  const { request_id, title, body, ...fields } = sample.publish;
  expect(pins(preview.parse(sample.preview))).toEqual(fields);
  expect(sample.opened).toEqual(publication.parse(sample.opened));
  expect(topic.safeParse({ ...sample.hidden, body: "Private" }).success).toBe(false);
  expect(topic.safeParse({ ...sample.moderated, answer_id: 9 }).success).toBe(false);
  expect(preview.safeParse({ ...sample.preview, head_oid: "a".repeat(39) }).success).toBe(false);
});
test("fork metadata binds label, immutable ref, lifecycle and permission flags", () => {
  const pull = sample.pull;
  for (const fork of [
    pull.fork,
    sample.pending_author_fork,
    sample.guest_fork,
    sample.reopened_fork,
  ])
    expect(detail.parse({ ...pull, fork }).fork).toEqual(fork);
  for (const invalid of [
    { ref: "refs/git-platform/proposals/42/2" },
    { ref: "refs/git-platform/proposals/42/01" },
    { ref: "refs/git-platform/proposals/41/1" },
    { ref: "refs/heads/main" },
    { branch: "topic" },
    { source_id: null },
    { can_comment: false },
    { ready: false },
    { can_update: false },
  ])
    expect(detail.safeParse({ ...pull, fork: { ...pull.fork, ...invalid } }).success).toBe(false);
  expect(detail.safeParse({ ...pull, fork: undefined }).success).toBe(false);
});
test("sign-in returns only to canonical reply anchors, list filters or a creation route", () => {
  for (const path of [
    "/repos/7/discussions/3#reply-9",
    "/repos/7/discussions?category=qna&before=25",
    "/repos/7/discussions/new",
    "/repos/7/pulls/new?fork=1",
    "/notifications?state=community",
  ]) {
    const url = new URL(path, "https://example.invalid");
    expect(returnTarget(signIn(url).slice(6))).toBe(path);
  }
  for (const suffix of ["#reply-01", "#reply-1#more", "#reply-0", "#other", "#reply-9/x"])
    expect(returnTarget("?next=" + encodeURIComponent("/repos/7/discussions/3" + suffix))).toBe(
      "/",
    );
});
