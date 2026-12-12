import { positiveId } from "./api";

export function returnTarget(search: string) {
  const params = new URLSearchParams(search);
  const next = params.get("next");
  if (!next || params.getAll("next").length !== 1 || /[\\\u0000-\u001f\u007f#]/.test(next))
    return "/";
  const raw = next.split("?")[0]!;
  if (raw.startsWith("//")) return "/";
  const path = raw === "/" ? raw : raw.toLowerCase().replace(/\/+$/, "");
  const target = path + next.slice(raw.length);
  if (["/", "/new", "/account", "/explore", "/notifications"].includes(path)) return target;
  const match =
    /^\/repos\/(\d+)(?:\/(?:settings|search|(?:issues|pulls)(?:\/(?:new|([0-9]+)))?))?$/.exec(path);
  return match && positiveId.test(match[1]!) && (!match[2] || positiveId.test(match[2]))
    ? target
    : "/";
}

export function signIn({ pathname, search }: { pathname: string; search: string }) {
  return pathname === "/" ? "/login" : "/login?next=" + encodeURIComponent(pathname + search);
}
