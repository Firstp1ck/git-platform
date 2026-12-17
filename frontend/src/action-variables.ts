import { z } from "zod";
import { id } from "./api";
import { slug } from "./routes";
import { wellFormed } from "./action-requirements";

export const validEnvironment = (name: string) =>
  /^[A-Za-z0-9._-]{1,255}$/.test(name) && !/^[.]+$/.test(name);
export const validName = (name: string) =>
  /^[A-Za-z_][A-Za-z0-9_]{0,127}$/.test(name) && !/^github_/i.test(name);
export const bytes = (value: string) => new TextEncoder().encode(value).length;
const maxBytes = 49152;
const environmentLimit = 256 * 1024;

export function validValue(value: string) {
  return (
    value.length > 0 &&
    value.length <= maxBytes &&
    !value.includes("\0") &&
    wellFormed(value) &&
    bytes(value) <= maxBytes
  );
}

const fields = {
  name: z.string().refine((n) => validName(n) && n === n.toUpperCase()),
  size: id.max(maxBytes),
  updated_by: z.string().regex(slug),
  updated_at: z
    .string()
    .regex(/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)$/)
    .refine(
      (s) =>
        Number.isFinite(Date.parse(s)) && new Date(s).toISOString().slice(0, 19) === s.slice(0, 19),
    ),
};
const metadata = z.strictObject({ ...fields, version: id });
// Only the repository write endpoint limits the expected revision to ten digits.
export const writableRevision = (environment: string | null, version: number) =>
  environment !== null || version <= 9_999_999_999;
export type Variable = z.infer<typeof metadata>;
export type Listing = { environment: string | null; version: number | null; items: Variable[] };

function ordered(items: { name: string }[]) {
  return items.every((item, i) => !i || items[i - 1]!.name < item.name);
}
const total = (items: { name: string; size: number }[]) =>
  items.reduce((n, item) => n + item.name.length + item.size, 0);

export function variableList(environment: string | null): z.ZodType<Listing> {
  if (environment === null)
    return z
      .strictObject({ items: z.array(metadata).max(500) })
      .refine((l) => ordered(l.items))
      .transform(({ items }) => ({ environment: null, version: null, items }));
  return z
    .strictObject({
      environment: z
        .string()
        .refine((n) => validEnvironment(n) && n.toLowerCase() === environment.toLowerCase()),
      version: id,
      items: z.array(z.strictObject(fields)).max(100),
    })
    .refine((l) => ordered(l.items) && total(l.items) <= environmentLimit)
    .transform((l) => ({ ...l, items: l.items.map((item) => ({ ...item, version: l.version })) }));
}

export function variableDetail(environment: string | null, item: Variable) {
  return z
    .strictObject({
      ...fields,
      version: id,
      value: z.string().refine(validValue),
      ...(environment === null ? {} : { environment: z.literal(environment) }),
    })
    .refine(
      (row) =>
        row.name === item.name &&
        row.version === item.version &&
        row.updated_by === item.updated_by &&
        row.updated_at === item.updated_at &&
        row.size === item.size &&
        bytes(row.value) === row.size,
    );
}

export type Change = {
  name: string;
  environment: string | null;
  version: number;
  size: number;
  value: string | null;
};
export function receipt(
  change: Change,
): z.ZodType<{ name: string; version?: number; deleted?: true; environment?: string }> {
  const name = z.literal(change.name);
  const newer = id.refine((v) => v > change.version);
  const deleted = z.literal(true);
  if (change.environment === null) {
    return change.value === null
      ? z.strictObject({ name, deleted })
      : z.strictObject({ name, version: newer });
  }
  const env = { name, environment: z.literal(change.environment), version: newer };
  return change.value === null ? z.strictObject({ ...env, deleted }) : z.strictObject(env);
}

export type Draft = {
  original: Variable | null;
  version: number;
  name: string;
  text: string;
  escaped: boolean;
};
export function decode(draft: Draft): string | null {
  if (!draft.escaped) return draft.text;
  try {
    const value: unknown = JSON.parse(draft.text);
    return typeof value === "string" ? value : null;
  } catch {
    return null;
  }
}

export function problem(draft: Draft, list: Listing, value: string | null) {
  if (!validName(draft.name))
    return "Use 1–128 letters, digits or underscores. Start with a letter or underscore and avoid the GITHUB_ prefix.";
  const name = draft.name.toUpperCase();
  const current = list.items.find((i) => i.name === name);
  if (!draft.original && current)
    return "That name already exists. Choose another name or discard this draft to replace it.";
  if ((list.version ?? current?.version ?? 0) !== draft.version || (!!draft.original && !current))
    return "This draft is out of date. Discard it and review the current version before editing again.";
  if (!current && list.items.length >= (list.environment ? 100 : 500))
    return "This scope has reached its variable limit.";
  if (value === null) return "Enter a quoted JSON string with escaped line endings.";
  if (!validValue(value)) return "Enter 1–49,152 UTF-8 bytes without NUL.";
  if (
    list.environment &&
    total(list.items) - (current?.size ?? 0) + bytes(value) + (current ? 0 : name.length) >
      environmentLimit
  )
    return "Environment names and values together exceed 256 KiB.";
  return null;
}
