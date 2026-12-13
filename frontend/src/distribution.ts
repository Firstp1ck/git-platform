import { z } from "zod";
import { id, name } from "./api";

const gitId = z.string().regex(/^[0-9a-f]{40}$/);
export const branchTip = z.object({ name, oid: gitId });
export const tag = z.object({
  name,
  oid: gitId,
  kind: z.enum(["tag", "commit", "tree", "blob"]),
  target_kind: z.enum(["commit", "tree", "blob"]),
  commit: gitId.nullable(),
  release_id: id.nullable(),
});
export const tags = z.object({ items: z.array(tag) });
export type Tag = z.infer<typeof tag>;
export const maxSize = 16 * 1024 * 1024;
export const filename = /^[A-Za-z0-9][A-Za-z0-9._ -]{0,119}(?<![. ])$/;
export const packagePart = /^[a-z0-9][a-z0-9._-]{0,63}$/;
export const fileMetadata = z.object({
  id,
  filename: z.string().regex(filename),
  size: id.max(maxSize),
  sha256: z.string().regex(/^[0-9a-f]{64}$/),
  author: name,
  created_at: name,
  removed_at: name.nullable(),
});
export const file = fileMetadata.extend({ media: z.enum(["png", "jpeg", "webm", "mp4", "other"]) });
export type FileInfo = z.infer<typeof file>;
const attachment = file.extend({
  target: z.enum(["issue", "pull", "issue_comment", "comment", "thread", "reply"]),
  target_id: id,
});
export type Target = { target: z.infer<typeof attachment>["target"]; target_id: number };
export const attachments = z.object({ items: z.array(attachment), next: id.nullable() });
export const assets = z.object({ items: z.array(file), next: id.nullable() });
export const receipt = z.object({ id });
const source = z.object({ kind: z.enum(["tag", "branch"]), name, oid: gitId, commit: gitId });
export type Source = z.infer<typeof source>;
const state = z.enum(["current", "moved", "missing"]);
const published = z.object({ id, author: name, created_at: name, source });
const releaseSummary = published.extend({ title: name });
const packageSummary = published.extend({ name, version: name, file });
export const releases = z.object({ items: z.array(releaseSummary), next: id.nullable() });
export const packages = z.object({ items: z.array(packageSummary), next: id.nullable() });
export const release = releaseSummary.extend({ notes: z.string(), source_state: state });
export const packageDetail = packageSummary.extend({ source_state: state });

export function tagLink(root: string, name: string, oid?: string, path = "", view = "tree") {
  return root + "/tags?" + new URLSearchParams(oid ? { name, oid, path, view } : { name });
}
