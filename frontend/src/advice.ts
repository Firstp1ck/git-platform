import { useEffect, useRef } from "react";
import { z } from "zod";
import { id, name, validLength, type Failure } from "./api";

export const routes = [
  "openai-api",
  "openai-codex",
  "google-api",
  "google-antigravity",
  "anthropic-api",
  "anthropic-claude-code",
] as const;
const route = z.enum(routes);
export type Route = z.infer<typeof route>;
export const providers = ["OpenAI", "Google", "Anthropic"] as const;
export const methods: Record<Route, { provider: (typeof providers)[number]; tool?: string }> = {
  "openai-api": { provider: "OpenAI" },
  "openai-codex": { provider: "OpenAI", tool: "Codex" },
  "google-api": { provider: "Google" },
  "google-antigravity": { provider: "Google", tool: "Antigravity" },
  "anthropic-api": { provider: "Anthropic" },
  "anthropic-claude-code": { provider: "Anthropic", tool: "Claude Code" },
};
export function routeLabel(value: Route) {
  const { provider, tool } = methods[value];
  return provider + " · " + (tool ? tool + " (signed-in tool)" : "Direct API");
}

const choices = z.array(route).refine((values) => new Set(values).size === values.length);
const version = z.number().int().nonnegative();
export const advicePolicy = z.object({ version, available: choices, enabled: choices });
export type AdvicePolicy = z.infer<typeof advicePolicy>;

// A disabled route can reflect an operator change without a new policy version.
// Recheck once per denial, even if the host keeps refusing the read.
export function useDisabledRoute(error: Failure | undefined, loaded: boolean, refresh: () => void) {
  const disabled = error?.status === 403 && error.code === "advice_disabled";
  const refreshed = useRef(false);
  useEffect(() => {
    if (disabled && !refreshed.current) {
      refreshed.current = true;
      refresh();
    } else if (loaded && !disabled) refreshed.current = false;
  }, [disabled, loaded, refresh]);
  return disabled;
}

export const modelName = /^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$/;
const oid = z.string().regex(/^[a-f0-9]{40}$/);
const pins = z.object({
  generation: id,
  base_oid: oid,
  head_oid: oid,
  route,
  model: z.string().regex(modelName),
});
export const advice = z.object({
  items: z
    .array(
      pins.extend({
        id,
        author: name,
        // Match Python str.strip(). JS trim() would discard a valid U+FEFF entry.
        body: name.refine(
          (value) => /[^\p{White_Space}\u001c-\u001f]/u.test(value) && validLength(value, 16000),
        ),
        created_at: name,
      }),
    )
    .max(25),
  next: id.nullable(),
});

export function shellOrigin(origin: string) {
  const loopback = /^http:\/\/127\.0\.0\.1(?::([1-9]\d{0,4}))?$/.exec(origin);
  if (loopback && Number(loopback[1] ?? 80) <= 65535)
    return (
      "env -u GIT_PLATFORM_HTTPS_ORIGIN GIT_PLATFORM_URL='http://127.0.0.1:" +
      (loopback[1] ?? "80") +
      "'"
    );
  const https = /^https:\/\/([a-z0-9.-]{1,253})(?::([1-9]\d{0,4}))?$/.exec(origin);
  if (!https || Number(https[2] ?? 443) > 65535) return;
  const labels = https[1]!.split(".");
  if (
    !labels.every((part) => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(part)) ||
    labels.every((part) => /^(?:\d+|0x[a-f0-9]+)$/.test(part))
  )
    return;
  return "env -u GIT_PLATFORM_URL GIT_PLATFORM_HTTPS_ORIGIN='" + origin + "'";
}

const inputs = pins.extend({ repo_id: id, number: id, version });
export function previewCommand(origin: string, input: unknown) {
  const prefix = shellOrigin(origin);
  const result = inputs.safeParse(input);
  if (!prefix || !result.success) return;
  const p = result.data;
  return [
    prefix,
    "python3.13 cli/gp.py advice preview",
    "'" + p.repo_id + "'",
    "'" + p.number + "'",
    "--route '" + p.route + "'",
    "--model '" + p.model + "'",
    "--version '" + p.version + "'",
    "--generation '" + p.generation + "'",
    "--base-oid '" + p.base_oid + "'",
    "--head-oid '" + p.head_oid + "'",
  ].join(" ");
}
