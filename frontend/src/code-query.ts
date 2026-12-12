import { positiveId, validLength } from "./api";

export const searchPath = "/search/code";
export function readQuery(params: URLSearchParams, returning = false) {
  const repo = params.get(returning ? "scopeRepo" : "repo") ?? "";
  const ref = params.get(returning ? "scopeRef" : "ref") ?? "";
  const q = params.get("q") ?? "";
  const mode = params.get("mode") ?? "literal";
  const definitions = mode === "symbol" && params.get("definitions") === "1";
  const before = params.get("before") ?? "";
  return { q, mode, repo, ref, before, definitions };
}
export type Query = ReturnType<typeof readQuery>;

export function queryError({ q, mode, repo, ref, before }: Query) {
  if (!["literal", "regex", "symbol"].includes(mode))
    return "Choose literal, regex or symbol search.";
  if (!q.trim() || !validLength(q, 200) || /[\r\n]/.test(q))
    return "Enter one line of up to 200 characters.";
  if (mode === "symbol" && !/^[A-Za-z_][A-Za-z0-9_]*$/.test(q))
    return "Start a symbol with an ASCII letter or underscore. Use only letters, digits and underscores.";
  if (repo && !positiveId.test(repo)) return "Enter a positive repository ID.";
  if (ref && !repo) return "Specify a repository ID to search a branch.";
  if (before && (repo || !positiveId.test(before)))
    return "This page is invalid. Search again to start at the first page.";
  return "";
}

export function searchParams(
  { q, mode, repo, ref, before, definitions }: Query,
  destination: "api" | "search" | "code",
) {
  const params = new URLSearchParams({ q, mode });
  if (repo) params.set(destination === "code" ? "scopeRepo" : "repo", repo);
  if (ref) params.set(destination === "code" ? "scopeRef" : "ref", ref);
  if (before) params.set("before", before);
  if (definitions && mode === "symbol" && destination !== "api") params.set("definitions", "1");
  return params;
}
export function searchLink(query: Query) {
  return searchPath + "?" + searchParams(query, "search");
}

export function resultLink(
  query: Query,
  id: number,
  ref: string,
  oid: string,
  path: string,
  line: number,
) {
  const params = searchParams(query, "code");
  params.set("origin", "code");
  params.set("ref", ref);
  params.set("path", path);
  params.set("view", "blob");
  params.set("line", String(line));
  params.set("oid", oid);
  return "/repos/" + id + "?" + params;
}
