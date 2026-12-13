import { positiveId } from "./api";

export function returnTarget(search: string) {
  const params = new URLSearchParams(search);
  const next = params.get("next");
  if (!next || params.getAll("next").length !== 1 || /[\\\u0000-\u001f\u007f#]/.test(next))
    return "/";
  const raw = next.split("?")[0]!;
  if (!raw.startsWith("/") || raw.startsWith("//")) return "/";
  const path = raw === "/" ? raw : raw.toLowerCase().replace(/\/+$/, "");
  const target = path + next.slice(raw.length);
  if (
    [
      "/",
      "/new",
      "/account",
      "/account/pins",
      "/feed",
      "/explore",
      "/notifications",
      "/activity",
      "/starred",
      "/search/code",
    ].includes(path)
  )
    return target;
  const parts = path.split("/");
  if (parts[1] === "people" && parts.length === 3 && slug.test(parts[2]!)) return target;
  if (parts[1] === "r" && parts.length === 4 && slug.test(parts[2]!) && slug.test(parts[3]!))
    return target;
  const match =
    /^\/repos\/(\d+)(?:\/(?:settings|search|stargazers|tags|(?:projects|runs|contributions)(?:\/([0-9]+))?|(?:issues|pulls|releases|packages)(?:\/(?:new|([0-9]+)))?))?$/.exec(
      path,
    );
  return match &&
    positiveId.test(match[1]!) &&
    match.slice(2).every((value) => !value || positiveId.test(value))
    ? target
    : "/";
}

export function signIn({ pathname, search }: { pathname: string; search: string }) {
  return pathname === "/" && !search
    ? "/login"
    : "/login?next=" + encodeURIComponent(pathname + search);
}

export const slug = /^[a-z0-9][a-z0-9_-]{0,63}$/;
export function cursor(params: URLSearchParams, field = "before") {
  const value = params.get(field);
  return value && positiveId.test(value) ? value : null;
}
export function pageLink(
  path: string,
  params: URLSearchParams,
  value: number | string | null,
  field = "before",
) {
  const next = new URLSearchParams(params);
  if (value) next.set(field, String(value));
  else next.delete(field);
  return path + (next.size ? "?" + next : "");
}
