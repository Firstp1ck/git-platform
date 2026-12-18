import { expect, test } from "bun:test";
import a from "../../../wiki/fixtures/actions.json";
import { jobLog, logPage, logPart, pageSize } from "../../src/action-logs";
import { returnTarget } from "../../src/routes";

const schema = jobLog(51, 103);
const log = schema.parse(a.logs);
function single(content: string, line_count: number) {
  return schema.parse({ ...a.logs, chunks: [{ ...a.logs.chunks[0], content, line_count }] });
}

test("logs belong to the selected row and every chunk must agree", () => {
  expect(jobLog(51, 107).parse(a.logs_empty).chunks).toEqual([]);
  expect(schema.parse({ ...a.logs, expires_at: null }).expires_at).toBeNull();
  for (const change of [
    { job_id: 101 },
    { run_id: 52 },
    { attempt_number: 0 },
    { published_at: null },
    { published_at: "2026-02-30T00:00:00Z" },
    { expires_at: "tomorrow" },
    { truncated: true },
    { extra: 1 },
  ]) {
    expect(schema.safeParse({ ...a.logs, ...change }).success).toBeFalse();
  }
  for (const change of [
    { seq: 5 },
    { line_start: 7 },
    { line_count: 2 },
    { step_ordinal: -1 },
    { phase: "future" },
    { content: "" },
    { truncated: true },
    { truncated: 1 },
    { extra: 1 },
  ]) {
    const chunks = [...a.logs.chunks.slice(0, -1), { ...a.logs.chunks.at(-1), ...change }];
    expect(schema.safeParse({ ...a.logs, chunks }).success).toBeFalse();
  }
  expect(single("\r\n\npartial", 3).chunks[0]!.line_count).toBe(3);
});

test("literal search precedes escaping, keeps chunk boundaries and merges context", () => {
  const find = (text: string) => logPage(log, text, 2, 0).lines.map((line) => line.number);
  expect(find("[a].*")).toEqual([2, 3, 4]);
  expect(find("NEEDLE")).toEqual([]);
  expect(find("\u202e")).toEqual([2, 3, 4]);
  expect(find("end\ntwo")).toEqual([]);
  expect(find("needle")).toEqual([2, 3, 4, 6]);
  const mixed = single("a\nx\nx\nx\nb\nc\nd\ne\nx", 9);
  expect(logPage(mixed, "x", 1, 0).lines.map((l) => l.number)).toEqual([1, 2, 3, 4, 5, 8, 9]);
  expect(logPage(mixed, "x\nx\n", 0, 0).lines.map((l) => l.number)).toEqual([2, 3, 4]);
});

test("bounded pages reach distant matches and preserve surrogate pairs", () => {
  const many = single("x\n".repeat(300000) + "last", 300001);
  expect(logPage(many, "last", 0, 0).lines[0]!.number).toBe(300001);
  const first = logPage(many, "x", 2, 0);
  expect(first.more).toBeTrue();
  expect(first.lines).toHaveLength(pageSize);
  expect(logPage(many, "x", 2, 1).lines[0]!.number).toBe(pageSize + 1);
  const line = logPage(
    single("a".repeat(999) + "😀" + "b".repeat(100000) + "last", 1),
    "last",
    0,
    0,
  ).lines[0]!;
  const part = logPart(line, 0);
  expect(part.text).toBe("a".repeat(999));
  expect(logPart(line, 1000).text.startsWith("😀")).toBeTrue();
  expect(logPart(line, line.match!).text).toBe("last");
});

test("sign-in returns only to a valid log route", () => {
  const path = "/repos/7/actions/runs/51/jobs/103/logs?before=52";
  const target = (next: string) => returnTarget("?next=" + encodeURIComponent(next));
  expect(target(path)).toBe(path);
  for (const id of ["0", "01", "9007199254740992", "a"])
    expect(target(path.replace("103", id))).toBe("/");
});
