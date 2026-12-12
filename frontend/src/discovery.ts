import { z } from "zod";
import { id, name, oid, repo, lifecycle } from "./api";

const count = z.number().int().nonnegative();
export const profile = z.object({
  user: name,
  bio: z.string(),
  repositories: count,
  contributions: count,
});
export const social = z.object({
  stars: count,
  starred: z.boolean(),
  source: repo.nullable(),
  can_star: z.boolean(),
  can_fork: z.boolean(),
});
export const stargazers = z.object({
  items: z.array(z.object({ id, user: name })),
  next: id.nullable(),
});
export const created = z.object({ id });
export const projects = z.object({ items: z.array(z.object({ id, name })) });
const item = z.object({ number: id, title: name });
const issue = item.extend({ kind: z.literal("issue"), state: z.enum(["open", "closed"]) });
const pull = item.extend({ kind: z.literal("pull"), state: lifecycle });
export const targets = z.object({ items: z.array(z.discriminatedUnion("kind", [issue, pull])) });
export const columns = ["triage", "planned", "active", "done"] as const;
const position = { column: z.enum(columns) };
export const project = z.object({
  id,
  name,
  items: z.array(z.discriminatedUnion("kind", [issue.extend(position), pull.extend(position)])),
});
export type Card = z.infer<typeof project>["items"][number];

const hit = z.object({ path: name, line: id, text: z.string() });
const symbol = hit.extend({ definition: z.boolean() });
function scans(match: typeof hit | typeof symbol) {
  return z.object({
    items: z.array(
      z.discriminatedUnion("status", [
        z.object({ repo, ref: name, oid, status: z.literal("ok"), items: z.array(match) }),
        z.object({
          repo,
          ref: z.null(),
          oid: z.null(),
          status: z.enum(["empty", "too_large", "unsupported", "unavailable"]),
          items: z.array(hit).max(0),
        }),
      ]),
    ),
    next: id.nullable(),
  });
}
export const matches = scans(hit);
export const symbols = scans(symbol);
export type Scan = z.infer<typeof matches>["items"][number];
