import { z } from "zod";
import { id } from "./api";
import { validJob } from "./action-requirements";
import type { Job, Run } from "./action-runs";

const maxNodes = 256;
const key = z.string().refine(validJob);
const declaration = z.strictObject({
  key,
  kind: z.enum(["job", "call"]),
  parent: key.nullable(),
  needs: z.array(key).max(maxNodes - 1),
});

export const runGraph = z.strictObject({
  run_id: id,
  attempt_id: id.nullable(),
  attempt_number: id.nullable(),
  nodes: z.array(declaration).min(1).max(maxNodes).nullable(),
});
export type GraphNode = z.infer<typeof declaration> & {
  dependents: string[];
  members: string[];
  rows: Job[];
};

/** Null means no graph was recorded. Undefined means the response cannot describe this detail. */
export function matchGraph(run: Run, graph: z.infer<typeof runGraph>) {
  const latest = run.latest_attempt;
  if (
    graph.run_id !== run.id ||
    graph.attempt_id !== (latest?.id ?? null) ||
    graph.attempt_number !== (latest?.attempt_number ?? null)
  )
    return undefined;
  if (graph.nodes === null) return null;
  if (!latest) return undefined;

  const nodes = new Map<string, GraphNode>();
  let previous = "";
  for (const node of graph.nodes) {
    const path = node.key.split("/");
    path.pop();
    if (node.key <= previous || path.length > 10 || (path.join("/") || null) !== node.parent)
      return undefined;
    previous = node.key;
    nodes.set(node.key, { ...node, dependents: [], members: [], rows: [] });
  }
  for (const node of nodes.values()) {
    if (node.parent !== null) {
      const parent = nodes.get(node.parent);
      if (parent?.kind !== "call") return undefined;
      parent.members.push(node.key);
    }
    if (new Set(node.needs).size !== node.needs.length) return undefined;
    for (const name of node.needs) {
      const prerequisite = nodes.get(name);
      if (!prerequisite || prerequisite.parent !== node.parent) return undefined;
      prerequisite.dependents.push(node.key);
    }
  }

  // Only sibling dependencies contribute to cycles. Containment is checked by path above.
  const visiting = new Set<string>();
  const complete = new Set<string>();
  function cyclic(name: string): boolean {
    if (complete.has(name)) return false;
    if (visiting.has(name)) return true;
    visiting.add(name);
    if (nodes.get(name)!.needs.some(cyclic)) return true;
    visiting.delete(name);
    complete.add(name);
    return false;
  }
  for (const node of nodes.values()) {
    if ((node.kind === "call" && !node.members.length) || cyclic(node.key)) return undefined;
  }
  for (const row of latest.jobs) {
    const node = nodes.get(row.job_id);
    if (node?.kind !== "job" || row.call_path !== (node.parent ?? ".")) return undefined;
    node.rows.push(row);
  }
  return nodes;
}
