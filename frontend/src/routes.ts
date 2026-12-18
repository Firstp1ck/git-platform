import { positiveId } from "./api";

export function returnTarget(search: string) {
  const params = new URLSearchParams(search);
  const next = params.get("next");
  if (!next || params.getAll("next").length !== 1 || /[\\\u0000-\u001f\u007f]/.test(next))
    return "/";
  const [address, fragment, ...extra] = next.split("#");
  if (
    fragment !== undefined &&
    (extra.length ||
      !/^reply-[1-9]\d{0,17}$/.test(fragment) ||
      !/^\/repos\/\d+\/discussions\/\d+\/?(?:\?|$)/i.test(address!))
  )
    return "/";
  const raw = address!.split("?")[0]!;
  if (!raw.startsWith("/") || raw.startsWith("//")) return "/";
  const path = raw === "/" ? raw : raw.toLowerCase().replace(/\/+$/, "");
  const target = path + next.slice(raw.length);
  if (
    [
      "/",
      "/new",
      "/account",
      "/account/pins",
      "/account/appearance",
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
  if (
    /^\/repos\/[1-9]\d{0,17}\/spaces(?:\/[a-f0-9]{32}(?:\/(?:access|code|pulls(?:\/(?:new|[1-9]\d{0,17}))?))?)?$/.test(
      path,
    )
  )
    return path;
  const settings = /^\/repos\/(\d+)\/actions\/(?:variables|secrets|environments)$/.exec(path);
  if (settings) return validLogId(settings[1]!) ? path : "/";
  const deployments = /^\/repos\/(\d+)\/actions\/deployments(?:\/(\d+))?$/.exec(path);
  if (deployments) {
    return validLogId(deployments[1]!) &&
      (!deployments[2] || validLogId(deployments[2])) &&
      deploymentQuery(next.slice(raw.length))
      ? target
      : "/";
  }
  const caches = /^\/repos\/(\d+)\/actions\/caches$/.exec(path);
  if (caches) {
    const before = cacheCursor(next.slice(raw.length));
    if (!validLogId(caches[1]!) || before === undefined) return "/";
    return path + (before ? "?before=" + before : "");
  }
  const promotion = /^\/repos\/(\d+)\/actions\/runs\/(\d+)\/artifacts\/(\d+)\/promote$/.exec(path);
  if (promotion) return promotion.slice(1).every(validLogId) ? target : "/";
  const log = /^\/repos\/(\d+)\/actions\/runs\/(\d+)\/jobs\/(\d+)\/logs$/.exec(path);
  if (log) return log.slice(1).every(validLogId) ? target : "/";
  const match =
    /^\/repos\/(\d+)(?:\/(?:settings|search|stargazers|tags|actions(?:\/(?:requirements|runs(?:\/([0-9]+))?|([0-9]+)(?:\/dispatch)?))?|(?:projects|runs|contributions)(?:\/([0-9]+))?|(?:issues|pulls|discussions|releases|packages)(?:\/(?:new|([0-9]+)))?))?$/.exec(
      path,
    );
  return match &&
    positiveId.test(match[1]!) &&
    match.slice(2).every((value) => !value || positiveId.test(value))
    ? target
    : "/";
}

export function signIn({
  pathname,
  search,
  hash = "",
}: {
  pathname: string;
  search: string;
  hash?: string;
}) {
  return pathname === "/" && !search
    ? "/login"
    : "/login?next=" +
        encodeURIComponent(
          pathname +
            search +
            (/^#reply-[1-9]\d{0,17}$/.test(hash) && /\/discussions\/\d+\/?$/i.test(pathname)
              ? hash
              : ""),
        );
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

/** null is the newest page. An invalid query must never silently open it. */
export function cacheCursor(search: string) {
  if (!search) return null;
  const params = new URLSearchParams(search);
  const value = params.get("before");
  return params.size === 1 && value && validLogId(value) ? value : undefined;
}

export function validLogId(value: string) {
  return positiveId.test(value) && Number.isSafeInteger(Number(value));
}

export function deploymentQuery(search: string) {
  const params = new URLSearchParams(search);
  const environment = params.get("environment");
  const before = params.get("before");
  if (
    params.size !== Number(environment !== null) + Number(before !== null) ||
    (before !== null && !validLogId(before)) ||
    (environment !== null &&
      (!/^[A-Za-z0-9._-]{1,255}$/.test(environment) || /^\.+$/.test(environment)))
  )
    return null;
  return { environment, before };
}
