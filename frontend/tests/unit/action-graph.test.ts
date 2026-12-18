import { expect, test } from "bun:test";
import a from "../../../wiki/fixtures/actions.json";
import { matchGraph, runGraph } from "../../src/action-graph";
import { runDetail } from "../../src/action-runs";

const detail = runDetail.parse(a.run);
const ids = { run_id: 51, attempt_id: 62, attempt_number: 2 };
const build = { key: "build", kind: "job", parent: null, needs: [] };
const skipped = { ...build, key: "skipped" };
const testJob = { ...build, key: "test", needs: ["skipped", "build"] };
const nodes = [build, skipped, testJob];

test("the latest attempt owns the graph and all its matrix rows", () => {
  const graph = runGraph.parse({ ...ids, nodes });
  const matched = matchGraph(detail, graph)!;
  expect(matched.get("test")!.needs).toEqual(["skipped", "build"]);
  expect(matched.get("test")!.rows.map((j) => j.id)).toEqual([105, 106]);
  expect(matched.get("build")!.dependents).toEqual(["test"]);
  expect(matched.get("build")!.rows[0]!.reused_from).toBe(101);
  for (const change of [
    { run_id: 52 },
    { attempt_id: 61 },
    { attempt_number: 1 },
    { attempt_id: null },
    { attempt_number: null },
  ]) {
    expect(matchGraph(detail, { ...graph, ...change })).toBeUndefined();
    expect(matchGraph(detail, { ...graph, ...change, nodes: null })).toBeUndefined();
  }
  expect(matchGraph(detail, { ...graph, nodes: null })).toBeNull();
  expect(
    matchGraph(
      { ...detail, latest_attempt: null },
      { ...graph, attempt_id: null, attempt_number: null, nodes: null },
    ),
  ).toBeNull();
});

test("a nested job belongs to its immediate call and needs only siblings", () => {
  const nested = structuredClone(detail);
  const row = nested.latest_attempt!.jobs[0]!;
  row.job_id = "_A/deploy-2/build";
  row.call_path = "_A/deploy-2";
  const outer = { ...build, key: "_A", kind: "call" };
  const inner = { ...outer, key: row.call_path, parent: "_A" };
  const member = { ...build, key: row.job_id, parent: row.call_path };
  const other = { ...member, key: "_A/deploy-2/test", needs: [member.key] };
  const graph = runGraph.parse({
    ...ids,
    nodes: [outer, inner, member, other, skipped, { ...testJob, needs: ["_A"] }],
  });
  const matched = matchGraph(nested, graph)!;
  expect(matched.get("_A")!.members).toEqual([inner.key]);
  expect(matched.get("_A")!.dependents).toEqual(["test"]);
  expect(matched.get(member.key)!.dependents).toEqual([other.key]);
  expect(matched.get(member.key)!.rows).toEqual([row]);
  expect(matched.get(other.key)!.rows).toEqual([]);
  for (const change of [
    { parent: null },
    { parent: "_A" },
    { needs: ["skipped"] },
    { needs: [inner.key] },
  ]) {
    expect(
      matchGraph(nested, {
        ...graph,
        nodes: graph.nodes!.map((n) => (n.key === member.key ? { ...n, ...change } : n)),
      }),
    ).toBeUndefined();
  }
  row.call_path = "_A";
  expect(matchGraph(nested, graph)).toBeUndefined();
});

test("inconsistent declarations, cycles and unowned rows fail as a whole", () => {
  const call = { ...build, kind: "call" };
  for (const invalid of [
    [skipped, build, testJob],
    [build, ...nodes],
    [build, skipped],
    [build, { ...build, key: "build/b", parent: "build" }, skipped, testJob],
    [...nodes, { ...build, key: "x/y", parent: "x" }],
    [...nodes, { ...call, key: "z" }],
    [call, { ...build, key: "build/b", parent: "build" }, skipped, testJob],
    [{ ...build, needs: ["test"] }, skipped, testJob],
    ...[["test"], ["missing"], ["build", "build"]].map((needs) => [
      build,
      skipped,
      { ...testJob, needs },
    ]),
  ])
    expect(matchGraph(detail, runGraph.parse({ ...ids, nodes: invalid }))).toBeUndefined();
});

test("only the bounded public graph shape is accepted", () => {
  const many = Array.from({ length: 256 }, (_, i) => ({
    ...build,
    key: "a" + String(i).padStart(3, "0"),
  }));
  expect(runGraph.safeParse({ ...ids, nodes: many }).success).toBe(true);
  expect(runGraph.safeParse({ ...ids, nodes: [{ ...build, key: "a".repeat(128) }] }).success).toBe(
    true,
  );
  for (const invalid of [
    { ...ids, nodes, contexts: {} },
    { ...ids, nodes: [] },
    { ...ids, nodes: [...many, build] },
    ...[
      { key: "a".repeat(129) },
      { key: "a//b" },
      { key: "../a" },
      { key: "a/1" },
      { kind: "step" },
      { parent: 1 },
      { needs: [1] },
      { plan: {} },
    ].map((change) => ({ ...ids, nodes: [{ ...build, ...change }] })),
  ])
    expect(runGraph.safeParse(invalid).success).toBe(false);
});
