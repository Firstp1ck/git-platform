import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { z } from "zod";

export const id = z.number().int().positive();
export const oid = z.string().regex(/^[a-f0-9]{40,64}$/);
export const name = z.string().min(1);
export const session = z.object({ user: name.nullable(), csrf: name });
export const repo = z.object({
  id,
  owner: name,
  name,
  role: z.enum(["owner", "writer", "reader", "visitor"]),
  visibility: z.enum(["private", "public"]),
  can_collaborate: z.boolean(),
  can_push: z.boolean(),
  can_administer: z.boolean(),
  can_request_access: z.boolean(),
  clone_url: name,
});
export const repos = z.object({ items: z.array(repo) });
export const explore = repos.extend({ next: id.nullable() });
const grant = z.enum(["reader", "writer"]);
export const grants = z.object({
  members: z.array(z.object({ user: name, role: grant })),
  teams: z.array(z.object({ name, role: grant, members: z.array(name) })),
  requests: z.array(z.object({ user: name, created_at: name })),
  next: name.nullable(),
});
export type Grants = z.infer<typeof grants>;
export const audit = z.object({
  items: z.array(
    z.object({ id, actor: name.nullable(), action: name, subject: name, created_at: name }),
  ),
  next: id.nullable(),
});
export const uuid = z.string().regex(/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/);
export const pendingForks = z.object({
  items: z.array(z.object({ id, name, request_id: uuid, source: repo.nullable() })),
  next: id.nullable(),
});
export type Reservation = z.infer<typeof pendingForks>["items"][number];
const scoped = z.object({
  id,
  repo_id: id,
  scope: z.enum(["read", "write"]),
  issuance_id: uuid,
});
export const tokens = z.object({
  items: z.array(
    z.discriminatedUnion("scope", [
      scoped,
      z.object({ id, repo_id: z.null(), scope: z.literal("account"), issuance_id: z.null() }),
    ]),
  ),
  next: id.nullable(),
});
export const issued = scoped.extend({ token: name });
const packageToken = scoped.extend({ scope: z.enum(["download", "publish"]) });
export const packageTokens = z.object({ items: z.array(packageToken), next: id.nullable() });
export const issuedPackage = packageToken.extend({
  token: z.string().regex(/^pkg_[a-zA-Z0-9_-]{43}$/),
});
const dispatchToken = z.object({ id, repo_id: id, workflow_id: id, issuance_id: uuid });
export const dispatchTokens = z.object({ items: z.array(dispatchToken), next: id.nullable() });
export const issuedDispatch = dispatchToken.extend({
  token: z.string().regex(/^run_[a-zA-Z0-9_-]{43}$/),
});
export type CreatedToken =
  z.infer<typeof issued> | z.infer<typeof issuedPackage> | z.infer<typeof issuedDispatch>;
export const recovery = z.object({ code: name });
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
export const lifecycle = z.enum(["open", "closed", "merged"]);
export const pull = z.object({
  state: lifecycle.optional(),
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
const fork = z.object({
  branch: name,
  head_oid: z.string().regex(/^[a-f0-9]{40}$/),
  ref: name,
  generation: id,
  ready: z.boolean(),
  can_comment: z.boolean(),
  can_update: z.boolean(),
  source_id: id.nullable(),
});
export type Fork = z.infer<typeof fork>;
export const detail = pull
  .extend({ comments: z.array(comment), fork: fork.optional() })
  .refine(({ author, head, state, number, fork }) => {
    if (!fork) return !head.includes(":");
    const prefix = "refs/git-platform/proposals/" + number + "/";
    const suffix = fork.ref.slice(prefix.length);
    return (
      head === author + ":" + fork.branch &&
      !fork.branch.includes(":") &&
      fork.ref.startsWith(prefix) &&
      positiveId.test(suffix) &&
      Number(suffix) <= fork.generation &&
      fork.can_update === (fork.source_id !== null) &&
      (!fork.can_update || (fork.ready && fork.can_comment && state === "open"))
    );
  });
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
const contribution = z.object({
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
});
export const activity = z.object({ items: z.array(contribution), next: id.nullable() });
export const notifications = z.object({
  items: z.array(contribution.extend({ state: z.enum(["inbox", "done"]) })),
  next: id.nullable(),
});
export type Contribution = z.infer<typeof contribution>;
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
    readonly status?: number,
    readonly write = false,
  ) {
    super(message);
  }
}

// Credential errors must never reflect the submitted values, even on malformed responses.
function credentialError(path: string, code: string, fallback: string) {
  switch (code) {
    case "invalid_credentials":
      return path === "/recover"
        ? "Check your username and recovery code."
        : "Check your username and password.";
    case "workflow_changed":
    case "workflow_disabled":
      return "Refresh workflows and select an enabled revision with external dispatch.";
    case "invalid_password":
      return "Check your current password.";
    case "invalid_input":
      return path === "/recover"
        ? "Use a nonblank password of 12–256 characters."
        : "Check the submitted fields.";
    case "request_id_conflict":
      return "This issuance ID was already used.";
    case "repository_not_found":
      return "This repository is unavailable. Check your membership.";
    case "forbidden":
      return "You no longer have permission for this action.";
    case "not_found":
      return "This token is unavailable. Check the active list.";
    case "limit_exceeded":
      return "The server limit was reached. Check your active tokens.";
    case "csrf_failed":
      return "The session check failed. Check your session before trying again.";
    default:
      return fallback;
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
    if (!response.ok) throw responseFailure(path, response, data, !!post);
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
  checkPermissions?: () => void;
  checking?: boolean;
  automationDenied?: boolean;
  generation?: number;
}>({
  user: null,
  csrf: "",
  fail: () => {},
});
export function useRead<T>(
  path: string | null,
  schema: z.ZodType<T>,
  retain = false,
  page: string | null = null,
  {
    version,
    withLifecycle,
    related,
  }: { version?: number; withLifecycle?: boolean; related?: boolean } = {},
) {
  const { fail, checkPermissions } = useContext(Access);
  const [generation, setGeneration] = useState(0);
  const retry = useCallback(() => {
    checkPermissions?.();
    setGeneration((n) => n + 1);
  }, [checkPermissions]);
  const [result, setResult] = useState<{
    path: string;
    page: string | null;
    generation: number;
    version?: number;
    legacy?: boolean;
    data?: T;
    error?: Failure;
  }>();
  useEffect(() => {
    if (!path) {
      setResult(undefined);
      return;
    }
    // Back can return to the previous page before this request settles.
    // Discard that page's access snapshot as soon as we leave it.
    setResult((previous) =>
      previous?.path === path && previous.page === page ? previous : undefined,
    );
    const controller = new AbortController();
    const { signal } = controller;
    async function read(url: string) {
      if (withLifecycle) {
        try {
          const data = await request(
            url + (url.includes("?") ? "&" : "?") + "lifecycle=1",
            schema,
            { signal },
          );
          return { data, legacy: false };
        } catch (error) {
          if (
            signal.aborted ||
            !(error instanceof Failure) ||
            error.status !== 400 ||
            error.code !== "invalid_input"
          )
            throw error;
        }
      }
      return { data: await request(url, schema, { signal }), legacy: !!withLifecycle };
    }
    read(path).then(
      ({ data, legacy }) => {
        if (signal.aborted) return;
        setResult({ path, page, generation, version, data, legacy });
      },
      (error: Failure) => {
        if (signal.aborted) return;
        // A denied fork or upstream lookup must not evict the current repository.
        if (!related || error.status === 401 || error.code === "csrf_failed") fail(error);
        setResult((previous) => ({
          path,
          page,
          generation,
          version,
          legacy: previous?.legacy,
          error,
          data:
            retain &&
            error.status !== 401 &&
            error.status !== 403 &&
            error.code !== "repository_not_found" &&
            previous?.path === path &&
            previous.page === page
              ? previous.data
              : undefined,
        }));
      },
    );
    return () => controller.abort();
  }, [path, page, schema, generation, fail, retain, version, withLifecycle, related]);
  const matching = result?.path === path && result.page === page ? result : undefined;
  const current =
    matching?.generation === generation && matching.version === version ? matching : undefined;
  const data = retain ? matching?.data : current?.data;
  return {
    data,
    legacy: matching?.legacy,
    generation,
    error: current?.error,
    refreshing: !!data && !current,
    retry,
  };
}

// An ambiguous response keeps the original fields and UUID together. A retry
// must still address that operation even if branches have moved in the meantime.
export function useWrite<T>(
  path: string,
  schema: z.ZodType<T>,
  replayable = false,
  permitted = true,
) {
  const { csrf, fail, checking } = useContext(Access);
  const [error, setError] = useState<Failure>();
  const [pending, setPending] = useState(false);
  type Attempt = { path: string; payload: Record<string, string>; request_id: string };
  const [attempt, setAttempt] = useState<Attempt>();
  const active = useRef<symbol | undefined>(undefined);
  const sending = useRef(false);
  useEffect(() => {
    active.current = permitted ? Symbol() : undefined;
    if (!permitted) {
      sending.current = false;
      setAttempt(undefined);
      setPending(false);
    }
    return () => {
      active.current = undefined;
    };
  }, [permitted]);
  async function send(
    body: Record<string, string>,
    success: (data: T) => void,
    rejected?: (error: Failure) => void,
    target = path,
  ) {
    // Only an explicit retry passes back the stored payload. A new action
    // may have identical fields but must never consume the previous receipt.
    if (
      checking ||
      !permitted ||
      sending.current ||
      !active.current ||
      (attempt && body !== attempt.payload)
    )
      return;
    if (replayable && !attempt && !crypto.randomUUID) {
      setError(
        new Failure(
          "secure_context",
          "Open this site over HTTPS or on loopback before submitting changes.",
        ),
      );
      return;
    }
    const permission = active.current;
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
      if (active.current !== permission) return;
      setAttempt(undefined);
      success(data);
    } catch (problem) {
      if (active.current !== permission) return;
      if (!(problem instanceof Failure)) throw problem;
      fail(problem);
      setError(problem);
      // CSRF and throttle checks can reject a retry before looking up its receipt.
      setAttempt(
        problem.uncertain || (attempt && (problem.code === "csrf_failed" || problem.status === 429))
          ? submission
          : undefined,
      );
      rejected?.(problem);
    } finally {
      if (active.current === permission) {
        sending.current = false;
        setPending(false);
      }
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

// A private error can include filenames, draft text or a submitted password.
// Display only known guidance, even when the host returns an unexpected envelope.
function spaceError(path: string, code: string, fallback: string) {
  switch (code) {
    case "space_changed":
      return "The audience or publication rules changed. Refresh and review the current people and rules before deciding again.";
    case "revision_changed":
      return "This review or a branch changed. Refresh and compare the current tips before submitting again.";
    case "mode_changed":
    case "mode_transition_required":
      return "The repository mode changed. Refresh access before continuing.";
    case "plan_changed":
      return "The preview changed or expired. Check the current settings and preview again.";
    case "hybrid_disabled":
      return "Hybrid storage is disabled. Ask the operator to enable it.";
    case "policy_conflict":
      return "A restriction conflicts with this action. Check branch protections, publication rules and matching file contents.";
    case "file_removed":
      return "This file has been withdrawn.";
    case "repository_not_found":
    case "not_found":
    case "forbidden":
      return path === "/repositories"
        ? "This host does not support the selected mode."
        : "This private view is unavailable. Check your access.";
    case "repo_exists":
      return "That repository name is taken. Choose another.";
    case "limit_exceeded":
      return "The server limit was reached. Check file sizes, storage and list limits.";
    case "request_id_conflict":
      return "That request ID was already used. Check the original result.";
    case "service_unavailable":
    case "recovery_required":
      return "The server is settling an earlier change. Check its status or contact the operator.";
    case "invalid_input":
      return "Check the names, selections and permissions, then try again.";
    default:
      return credentialError(path, code, fallback);
  }
}

const mirrorErrors: Record<string, string> = {
  auth_required: "Sign in again to manage mirrors.",
  forbidden: "Only the repository owner can manage mirrors.",
  repository_not_found: "This repository is unavailable. Check your access.",
  csrf_failed: "Check your session and try again.",
  invalid_input: "Check the connection, branch names and selected options.",
  limit_exceeded: "Check the size of the request and the number of existing mirrors.",
  not_found: "This mirror is unavailable.",
  mirror_changed: "The mirror or repository changed. Review the latest settings before continuing.",
  mirror_unavailable: "This action is unavailable in the current state. Check the mirror again.",
  mirror_busy: "Let the worker finish or ask the operator to run recovery before trying again.",
  destination_changed: "The connection changed. Check the URL and current revision.",
  mirror_exists: "This repository already has a mirror for that URL.",
  request_id_conflict: "That request ID was already used. Check the current mirrors.",
};

export function responseFailure(path: string, response: Response, data: unknown, post: boolean) {
  const error = z.object({ code: name, detail: name }).safeParse(data);
  if (path === "/repositories" && response.status === 404)
    return new Failure(
      "not_found",
      "This host does not support the selected mode.",
      false,
      404,
      post,
    );
  const fallback =
    response.status === 413
      ? "This request exceeds the server limit."
      : `The server returned HTTP ${response.status}.`;
  const code =
    response.status === 401
      ? (path === "/recover" || path === "/login") && error.data?.code === "invalid_credentials"
        ? "invalid_credentials"
        : "auth_required"
      : response.status === 413
        ? "limit_exceeded"
        : (error.data?.code ?? "http_error");
  if (/^\/repos\/\d+\/mirrors(?:\/|$)/.test(path)) {
    // A malformed server error can reflect a credential, even in the code field.
    const known = Object.hasOwn(mirrorErrors, code);
    return new Failure(
      known ? code : "http_error",
      known ? mirrorErrors[code]! : fallback,
      response.status >= 500 ||
        response.status === 408 ||
        (post && !error.success && ![401, 403, 413, 429].includes(response.status)),
      response.status,
      post,
    );
  }
  const wait = response.headers.get("Retry-After");
  const privateAction =
    path === "/repositories" ||
    /^\/repos\/\d+\/(?:mode|spaces|space-preview|space-confirm|space-plans)(?:[/?]|$)/.test(path);
  const sensitive =
    path === "/login" ||
    path === "/recover" ||
    path === "/account/recovery" ||
    /^\/account\/(?:(?:package|dispatch)-)?tokens(?:[/?]|$)/.test(path);
  return new Failure(
    code,
    response.status === 429
      ? "Too many attempts. " +
          (wait && /^[1-9]\d*$/.test(wait)
            ? "Try again in " + wait + " seconds."
            : "Try again later.")
      : privateAction
        ? spaceError(path, code, fallback)
        : sensitive
          ? credentialError(path, code, fallback)
          : (error.data?.detail ?? fallback),
    (response.status >= 500 && !(response.status === 503 && code === "recovery_required")) ||
      response.status === 408 ||
      (!!post && !error.success && ![401, 413, 429].includes(response.status)),
    response.status,
    post,
  );
}
