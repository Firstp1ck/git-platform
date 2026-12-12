import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { z } from "zod";

const id = z.number().int().positive();
const oid = z.string().regex(/^[a-f0-9]{40,64}$/);
const name = z.string().min(1);
export const session = z.object({ user: name.nullable(), csrf: name });
export const repo = z.object({
  id,
  owner: name,
  name,
  role: z.enum(["owner", "writer", "reader"]),
  clone_url: name,
});
export const repos = z.object({ items: z.array(repo) });
export const branches = z.object({ items: z.array(z.object({ name, oid })) });
export const tree = z.object({
  oid,
  items: z.array(z.object({ name, kind: z.enum(["tree", "blob", "unsupported"]) })),
});
export const preview = z.discriminatedUnion("kind", [
  z.object({ kind: z.literal("text"), text: z.string() }),
  z.object({ kind: z.enum(["binary", "unsupported", "too_large"]), text: z.null() }),
]);
export const blob = z.intersection(preview, z.object({ oid }));
export const pull = z.object({
  number: id,
  base: name,
  head: name,
  title: name,
  body: z.string(),
  author: name,
  created_at: name,
});
export const pulls = z.object({ items: z.array(pull) });
const tips = z.object({ base_oid: oid, head_oid: oid });
export const comment = tips.extend({ id, author: name, body: name, created_at: name });
export const detail = pull.extend({ comments: z.array(comment) });
export const comparison = z.object({
  revision: tips.extend({ merge_base_oid: oid }),
  files: z.array(name),
});

export const ack = z.object({ ok: z.literal(true) });
const authored = z.object({ author: name, created_at: name });
export const message = authored.extend({ id, body: name });
export const summary = authored.extend({
  number: id,
  title: name,
  state: z.enum(["open", "closed"]),
  parent: id.nullable(),
});
export const issues = z.object({ items: z.array(summary) });
export const issue = summary.extend({
  body: z.string(),
  comments: z.array(message),
  children: z.array(id),
  blocks: z.array(id),
  blocked_by: z.array(id),
  pulls: z.array(id),
});
export const thread = message.extend({
  base_oid: oid,
  head_oid: oid,
  merge_base_oid: oid,
  path: name,
  side: z.enum(["old", "new"]),
  line: id,
  excerpt: z.string(),
  state: z.enum(["open", "resolved"]),
  replies: z.array(message),
});
export const threads = z.object({ items: z.array(thread) });
export const results = z.object({
  oid,
  items: z.array(z.object({ path: name, line: id, text: z.string() })),
});
export const notifications = z.object({
  items: z.array(
    z.object({
      id,
      repo_id: id,
      owner: name,
      repo: name,
      number: id,
      title: name,
      kind: z.enum(["issue", "issue_comment", "pull", "comment", "thread", "reply"]),
      thread_id: id.nullable(),
      actor: name,
      created_at: name,
      state: z.enum(["inbox", "done"]),
    }),
  ),
  next: id.nullable(),
});
export type Issue = z.infer<typeof issue>;
export type Thread = z.infer<typeof thread>;
export type Notice = z.infer<typeof notifications>["items"][number];
export const positiveId = /^[1-9]\d{0,17}$/;

export type Repo = z.infer<typeof repo>;
export type Session = z.infer<typeof session>;
export type Preview = z.infer<typeof preview>;
export type Revision = z.infer<typeof comparison>["revision"];
export type Comment = z.infer<typeof comment>;

export class Failure extends Error {
  constructor(
    readonly code: string,
    message: string,
    readonly uncertain = false,
  ) {
    super(message);
  }
}

export async function request<T>(
  path: string,
  schema: z.ZodType<T>,
  options: { signal?: AbortSignal; post?: object; csrf?: string } = {},
): Promise<T> {
  const timeout = AbortSignal.timeout(20000);
  const { signal, post, csrf } = options;
  try {
    const response = await fetch("/api/v1" + path, {
      cache: "no-store",
      redirect: "error",
      mode: "same-origin",
      signal: signal ? AbortSignal.any([timeout, signal]) : timeout,
      ...(post && {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrf! },
        body: JSON.stringify(post),
      }),
    });
    const data: unknown = await response.json().catch(() => null);
    if (!response.ok) {
      const error = z.object({ code: name, detail: name }).safeParse(data);
      const fallback =
        response.status === 413
          ? "This request exceeds the server limit."
          : `The server returned HTTP ${response.status}.`;
      throw new Failure(
        response.status === 401
          ? "auth_required"
          : response.status === 413
            ? "limit_exceeded"
            : (error.data?.code ?? "http_error"),
        error.data?.detail ?? fallback,
        response.status >= 500 || response.status === 408,
      );
    }
    const result = schema.safeParse(data);
    if (!result.success)
      throw new Failure("bad_response", "The server returned an unexpected response.", true);
    return result.data;
  } catch (error) {
    if (error instanceof Failure) throw error;
    throw new Failure(
      "network",
      timeout.aborted ? "The request timed out after 20 seconds." : "Could not reach the server.",
      true,
    );
  }
}

export const Access = createContext<{
  user: string | null;
  csrf: string;
  fail: (error: Failure) => void;
}>({
  user: null,
  csrf: "",
  fail: () => {},
});
export function useRead<T>(path: string | null, schema: z.ZodType<T>, retain = false) {
  const { fail } = useContext(Access);
  const [generation, setGeneration] = useState(0);
  const retry = useCallback(() => setGeneration((n) => n + 1), []);
  const [result, setResult] = useState<{
    path: string;
    generation: number;
    data?: T;
    error?: Failure;
  }>();
  useEffect(() => {
    if (!path) {
      setResult(undefined);
      return;
    }
    const controller = new AbortController();
    const { signal } = controller;
    request(path, schema, { signal }).then(
      (data) => {
        if (signal.aborted) return;
        setResult({ path, generation, data });
      },
      (error: Failure) => {
        if (signal.aborted) return;
        fail(error);
        setResult((previous) => ({
          path,
          generation,
          error,
          data: retain && previous?.path === path ? previous.data : undefined,
        }));
      },
    );
    return () => controller.abort();
  }, [path, schema, generation, fail, retain]);
  const current = result?.path === path && result?.generation === generation ? result : undefined;
  const data = retain && result?.path === path ? result.data : current?.data;
  return { data, error: current?.error, refreshing: !!data && !current, retry };
}

// An ambiguous response keeps the original fields and UUID together. A retry
// must still address that operation even if branches have moved in the meantime.
export function useWrite<T>(path: string, schema: z.ZodType<T>, replayable = false) {
  const { csrf, fail } = useContext(Access);
  const [error, setError] = useState<Failure>();
  const [pending, setPending] = useState(false);
  type Attempt = { path: string; payload: Record<string, string>; request_id: string };
  const [attempt, setAttempt] = useState<Attempt>();
  const active = useRef(false);
  const sending = useRef(false);
  useEffect(() => {
    active.current = true;
    return () => {
      active.current = false;
    };
  }, []);
  async function send(
    body: Record<string, string>,
    success: (data: T) => void,
    rejected?: (error: Failure) => void,
    target = path,
  ) {
    // Only an explicit retry passes back the stored payload. A new action
    // may have identical fields but must never consume the previous receipt.
    if (sending.current || !active.current || (attempt && body !== attempt.payload)) return;
    sending.current = true;
    setPending(true);
    setError(undefined);
    const submission =
      attempt ??
      (replayable
        ? {
            path: target,
            payload: body,
            request_id: crypto.randomUUID(),
          }
        : undefined);
    const post = submission ? { ...submission.payload, request_id: submission.request_id } : body;
    try {
      const data = await request(submission?.path ?? target, schema, { post, csrf });
      if (!active.current) return;
      setAttempt(undefined);
      success(data);
    } catch (problem) {
      if (!active.current) return;
      if (!(problem instanceof Failure)) throw problem;
      fail(problem);
      setError(problem);
      // A rejected CSRF check happens before the server can look up a replay.
      setAttempt(
        problem.uncertain || (attempt && problem.code === "csrf_failed") ? submission : undefined,
      );
      rejected?.(problem);
    } finally {
      sending.current = false;
      if (active.current) setPending(false);
    }
  }
  return {
    send,
    pending,
    error,
    attempt,
    locked: pending || !!attempt,
    clearError: () => setError(undefined),
  };
}

export function validLength(value: string, limit: number) {
  return Array.from(value).length <= limit;
}
