import { useContext } from "react";
import { z } from "zod";
import { Access, id, name, useRead } from "./api";

const version = z.number().int().nonnegative();
export const community = z
  .object({
    outside: z.boolean(),
    version,
    visibility: z.enum(["public", "private"]),
    visibility_version: version,
    can_administer: z.boolean(),
    can_post: z.boolean(),
    can_propose: z.boolean(),
  })
  .refine((c) => !c.can_propose || (c.outside && c.visibility === "public"));
export type Community = z.infer<typeof community>;

export function useCommunity(root: string) {
  const { generation, checking } = useContext(Access);
  const read = useRead(root + "/community", community, true, null, { version: generation });
  return { ...read, paused: !!checking || read.refreshing || !!read.error };
}

export const categories = { general: "General", ideas: "Ideas", qna: "Q&A" };
export const category = z.enum(["general", "ideas", "qna"]);
export const topicState = z.enum(["open", "closed"]);
const summary = z
  .object({
    number: id,
    category,
    title: name.nullable(),
    author: name,
    created_at: name,
    state: topicState,
    version,
    hidden: z.boolean(),
    replies: version.max(100),
    answer_id: id.nullable(),
  })
  .refine(
    (t) =>
      t.hidden === (t.title === null) &&
      (t.answer_id === null || (!t.hidden && t.category === "qna")),
  );
export const topics = z.object({ items: z.array(summary).max(25), next: id.nullable() });
const message = z
  .object({ id, author: name, created_at: name, body: name.nullable(), hidden: z.boolean() })
  .refine((m) => m.hidden === (m.body === null));
export const topic = z
  .intersection(
    summary,
    z.object({
      body: name.nullable(),
      messages: z.array(message).max(100),
      can_reply: z.boolean(),
      can_answer: z.boolean(),
      can_moderate: z.boolean(),
    }),
  )
  .refine((t) =>
    t.hidden
      ? t.body === null && !t.messages.length && !t.can_reply && !t.can_answer
      : !!t.body &&
        t.messages.length === t.replies &&
        (t.answer_id === null || t.messages.some((m) => !m.hidden && m.id === t.answer_id)),
  );
export type Topic = z.infer<typeof topic>;
export const openedTopic = z.object({ number: id });
export const replyReceipt = z.object({ id });

export const events = {
  discussion: "started a discussion",
  discussion_reply: "replied to a discussion",
  answer: "accepted your answer",
  fork_pull: "opened a pull request from a fork",
  fork_update: "published a revision",
  fork_comment: "commented on your pull request",
};
export const timeline = z.object({
  items: z
    .array(
      z.object({
        id,
        repo_id: id,
        number: id,
        actor: name,
        created_at: name,
        kind: z.enum(Object.keys(events) as (keyof typeof events)[]),
      }),
    )
    .max(25),
  next: id.nullable(),
});

const sha = z.string().regex(/^[a-f0-9]{40}$/);
export const sources = z.object({ items: z.array(z.object({ id, name })).max(1000) });
export const preview = z
  .object({
    source_id: id,
    upstream_name: name,
    base: name,
    head: name,
    base_oid: sha,
    head_oid: sha,
    merge_base_oid: sha,
    visibility_version: version,
    source_visibility_version: version,
    generation: version,
    files: z.array(name).min(1).max(500),
  })
  .refine((p) => p.head_oid !== p.merge_base_oid && p.head_oid !== p.base_oid);
export type Preview = z.infer<typeof preview>;
export const publication = z.object({ number: id, generation: id, head_oid: sha });
export type Publication = z.infer<typeof publication>;

export function pins(p: Preview) {
  return {
    source_id: String(p.source_id),
    upstream_name: p.upstream_name,
    base: p.base,
    head: p.head,
    base_oid: p.base_oid,
    head_oid: p.head_oid,
    visibility_version: String(p.visibility_version),
    source_visibility_version: String(p.source_visibility_version),
    generation: String(p.generation),
    confirm: "publish-history",
  };
}
