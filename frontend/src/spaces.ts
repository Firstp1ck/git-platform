import { z } from "zod";
import { id, lifecycle, name, oid, uuid } from "./api";
import { fileMetadata } from "./distribution";
import { shellOrigin } from "./advice";

const version = z.number().int().nonnegative();
const opaque = z.string().regex(/^[0-9a-f]{32}$/);
const names = z.array(name);
export const modes = ["private", "hybrid", "public"] as const;
export type Mode = (typeof modes)[number];
export const modeView = z.object({
  mode: z.enum(modes),
  version,
  enabled: z.boolean(),
  can_create: z.boolean(),
  delegates: names,
  branches: names,
  paths: names,
  acknowledged: z.boolean(),
});
export type ModeView = z.infer<typeof modeView>;
const role = z.enum(["owner", "manager", "contributor", "reviewer", "viewer"]);
const summary = z.object({ id: opaque, name, version, role, sealed: z.boolean() });
export const spaces = z.object({ items: z.array(summary) });
const token = z.object({ id, scope: z.enum(["read", "write"]), issuance_id: uuid, version });
export const spaceToken = token.extend({ token: z.string().regex(/^spc_[a-zA-Z0-9_-]{43}$/) });
export const space = summary.extend({
  sealed: z.literal(false),
  members: z.array(
    z.object({
      user: name,
      role,
      source: z.enum(["owner", "direct", "delegation", "team"]),
      team: name.nullable(),
    }),
  ),
  publishers: z.array(z.object({ user: name, base: name })),
  rules: z.array(
    z.object({
      id,
      branch: name,
      base: name,
      paths: names.min(1),
      pushers: names.min(1),
      additions: z.boolean(),
      deletions: z.boolean(),
      active: z.boolean(),
      publisher: name,
    }),
  ),
  tokens: z.array(token),
  clone_url: name,
});
export type Space = z.infer<typeof space>;
export type Rule = Space["rules"][number];
export const manages = (role: Space["role"]) => role === "owner" || role === "manager";
export const writes = (role: Space["role"]) => manages(role) || role === "contributor";
export const plan = z.object({
  plan: opaque,
  sha256: z.string().regex(/^[a-f0-9]{64}$/),
  actor: name,
  project: name,
  action: name,
  space: opaque.nullable(),
  details: names.min(1),
  readers: names,
  expires_at: name.refine((s) => Number.isFinite(Date.parse(s))),
});
export const confirmed = z.object({ ok: z.literal(true), space: opaque.nullable() });
export type Decision = {
  mode: { mode: Mode; name: string; seal: string };
  scope: { branches: string[]; paths: string[] };
  acknowledge: Record<string, never>;
  delegate: { user: string; enabled: boolean };
  create: { name: string; base: string };
  invite: { user: string; team: string; role: string };
  consent: { token_id: string };
  remove: { user: string };
  restore: Record<string, never>;
  publisher: { user: string; base: string; enabled: boolean };
  copy: { file_id: string; destination: string };
  rule: Pick<Rule, "branch" | "base" | "paths" | "pushers" | "additions" | "deletions">;
  pause: { rule_id: string };
};
export const spaceFile = fileMetadata;
export const spaceFiles = z.object({ items: z.array(spaceFile) });
export const opened = z.object({ number: id });
const pull = opened.extend({
  title: name,
  author: name,
  base: name,
  head: name,
  state: lifecycle,
  generation: version,
  created_at: name,
});
export const spacePulls = z.object({ items: z.array(pull) });
const tips = { base_oid: oid.nullable(), head_oid: oid.nullable() };
export const spacePull = pull.extend({
  body: z.string(),
  ...tips,
  files: names,
  patch: z.string().nullable(),
  comments: z.array(
    z.object({
      id,
      author: name,
      body: z.string(),
      action: name,
      generation: version,
      ...tips,
      created_at: name,
    }),
  ),
});
export type SpacePull = z.infer<typeof spacePull>;
export function currentReview(pr: SpacePull, comment: SpacePull["comments"][number]) {
  return (
    comment.generation === pr.generation &&
    !!pr.base_oid &&
    !!pr.head_oid &&
    comment.base_oid === pr.base_oid &&
    comment.head_oid === pr.head_oid
  );
}
export function changesRequested(pr: SpacePull) {
  const blocked = new Set<string>();
  for (const comment of pr.comments) {
    if (!currentReview(pr, comment)) continue;
    if (comment.action === "request_changes") blocked.add(comment.author);
    if (comment.action === "approve") blocked.delete(comment.author);
  }
  return blocked.size > 0;
}
export const spaceStatus = z.object({
  items: z
    .array(
      z.object({
        sequence: id,
        branch: name,
        oid,
        state: z.enum([
          "private",
          "unchanged",
          "pending",
          "held",
          "authorized",
          "installed",
          "published",
          "recovery_required",
        ]),
        detail: z.string(),
        public_oid: oid.nullable(),
        pull: id.nullable(),
        created_at: name,
      }),
    )
    .max(50),
});
export const spaceAudit = z.object({
  items: z
    .array(z.object({ actor: name.nullable(), action: name, detail: z.string(), created_at: name }))
    .max(50),
});
export function spaceRemote(origin: string, project: number, detail: Space) {
  if (
    !shellOrigin(origin) ||
    !id.safeParse(project).success ||
    !opaque.safeParse(detail.id).success
  )
    return;
  const path = "/git/spaces/" + project + "/" + detail.id + ".git";
  if (detail.clone_url === origin + path) return detail.clone_url;
  const host = new URL(origin);
  if (
    !host.port &&
    detail.clone_url === origin + (host.protocol === "https:" ? ":443" : ":80") + path
  )
    return detail.clone_url;
}
