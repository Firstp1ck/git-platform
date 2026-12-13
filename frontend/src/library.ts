import { useMemo } from "react";
import { z } from "zod";
import { type Failure, id, name, positiveId, repo, useRead } from "./api";
import { slug } from "./routes";

export const languages = {
  c: "C",
  cpp: "C++",
  csharp: "C#",
  go: "Go",
  java: "Java",
  javascript: "JavaScript",
  kotlin: "Kotlin",
  php: "PHP",
  python: "Python",
  ruby: "Ruby",
  rust: "Rust",
  shell: "Shell",
  swift: "Swift",
  typescript: "TypeScript",
};
export const changes = {
  push: "Pushed",
  merge: "Merged",
  release: "Published a release",
  issue: "Opened an issue",
  issue_comment: "Commented on an issue",
  pull: "Opened a pull request",
  comment: "Commented on a pull request",
  thread: "Started a line discussion",
  reply: "Replied to a discussion",
};

const count = z.number().int().nonnegative();
const language = z.enum(Object.keys(languages) as (keyof typeof languages)[]);
const row = z.object({
  repo,
  stars: count,
  starred: z.boolean(),
  fork: z.boolean(),
  languages: z.array(z.object({ language, files: id })).nullable(),
  change: z
    .object({
      kind: z.enum(Object.keys(changes) as (keyof typeof changes)[]),
      at: name
        .regex(/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,3})?Z$/)
        .refine((value) => Number.isFinite(Date.parse(value))),
    })
    .nullable(),
});
export type LibraryRow = z.infer<typeof row>;
export const feed = z.object({
  items: z.array(row.extend({ overlap: z.array(language).min(1) })).max(25),
  signals: z.array(language),
  unknown_sources: count,
  unknown_candidates: count,
});
export const recent = z.object({ items: z.array(row).max(15), more: z.boolean() });
export const pinLimit = 12;
export const pins = z.object({
  items: z
    .array(repo.refine((item) => item.visibility === "public"))
    .max(pinLimit)
    .refine((items) => new Set(items.map((item) => item.id)).size === items.length),
});
export const editor = pins.extend({ version: count });
export const catalog = z.object({
  version: z.literal(1),
  operations: z.array(z.object({ path: name, method: name })).min(1),
});

export function libraryPage(page: number) {
  return z
    .object({
      items: z.array(row).max(25),
      page: z.literal(page),
      next: id.nullable(),
      total: count,
      unknown: count,
    })
    .refine(
      (data) =>
        data.items.length === Math.min(25, Math.max(0, data.total - (page - 1) * 25)) &&
        data.next === (data.total > page * 25 ? page + 1 : null),
    );
}
export function useLibrary(
  stars: boolean,
  params: URLSearchParams | null,
  visit: string | null = null,
) {
  const page = Number(params?.get("page") ?? 1);
  const schema = useMemo(() => libraryPage(page), [page]);
  const path = stars ? "/library/stars" : "/library";
  return useRead(params ? path + (params.size ? "?" + params : "") : null, schema, false, visit);
}

export function unsupported(error?: Failure) {
  return error?.status === 404 && error.code === "not_found";
}

export const filters = {
  ownership: { mine: "Mine", others: "Others" },
  role: { owner: "Owner", writer: "Writer", reader: "Reader", visitor: "Visitor" },
  visibility: { private: "Private", public: "Public" },
  kind: { original: "Original", fork: "Fork" },
  language: languages,
  days: { 7: "Last 7 days", 30: "Last 30 days", 90: "Last 90 days" },
};
export const labels = {
  q: "Owner or repository name",
  owner: "Exact owner",
  min_stars: "Minimum stars",
  ownership: "Ownership",
  role: "Role",
  visibility: "Visibility",
  kind: "Kind",
  language: "Language",
  days: "Changed within",
};
export const orders = {
  changed: "Last change",
  name: "Owner/name",
  stars: "Most stars",
  starred: "Recently starred",
};
export const validSearch = (q: string) => /^[ -~]{1,129}$/.test(q) && !!q.trim();
export const searchHint = "Use up to 129 printable ASCII characters, including a non-space.";

export function queryProblem(params: URLSearchParams, stars: boolean) {
  for (const [key, value] of params) {
    if (!key || !value || params.getAll(key).length !== 1)
      return "Use each parameter once with a nonempty value.";
    switch (key) {
      case "before":
        if (!stars || params.size !== 1 || !positiveId.test(value))
          return "Check the Stars page link. A legacy cursor must be used alone.";
        break;
      case "q":
        if (!validSearch(value)) return searchHint;
        break;
      case "owner":
        if (!slug.test(value))
          return "Use a lowercase username of up to 64 characters for the owner.";
        break;
      case "min_stars":
        if (!/^(0|[1-9]\d{0,17})$/.test(value))
          return "Enter a minimum star count of up to 18 digits without leading zeros.";
        break;
      case "page":
        if (!/^[1-9]\d{0,8}$/.test(value))
          return "Use a positive page number of up to nine digits without leading zeros.";
        break;
      case "sort":
        if (!Object.hasOwn(orders, value) || (!stars && value === "starred"))
          return "Choose an available sort order.";
        break;
      default:
        if (!Object.hasOwn(filters, key)) return "This search contains an unknown parameter.";
        if (value === "all" && key !== "days" && key !== "language") break;
        if (!Object.hasOwn(filters[key as keyof typeof filters], value))
          return "Check the selected filters.";
    }
  }
}
