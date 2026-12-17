import { z } from "zod";
import { id } from "./api";
import { validEnvironment, validName, validValue } from "./action-variables";
import { slug } from "./routes";

const timestamp = z
  .string()
  .regex(/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)$/)
  .refine(
    (s) =>
      Number.isFinite(Date.parse(s)) && new Date(s).toISOString().slice(0, 19) === s.slice(0, 19),
  );
const metadata = z.strictObject({
  name: z.string().refine((n) => validName(n) && n === n.toUpperCase()),
  version: id,
  created_at: timestamp,
  updated_at: timestamp,
  updated_by: z.string().regex(slug),
});
const items = z
  .array(metadata)
  .max(100)
  .refine((rows) => rows.every((row, i) => !i || rows[i - 1]!.name < row.name));

export type Listing = {
  environment: string | null;
  version: number | null;
  items: z.infer<typeof items>;
};
export function secretList(environment: string | null): z.ZodType<Listing> {
  if (environment === null)
    return z
      .strictObject({ items })
      .transform(({ items }) => ({ items, environment: null, version: null }));
  return z
    .strictObject({
      environment: z
        .string()
        .refine((n) => validEnvironment(n) && n.toLowerCase() === environment.toLowerCase()),
      version: id,
      items,
    })
    .refine((list) => list.items.every((row) => row.version <= list.version));
}

export type Change = {
  operation: "Create" | "Replace" | "Delete";
  environment: string | null;
  name: string;
  version: number;
};

export function problem(change: Change, list: Listing) {
  if (!validName(change.name))
    return "Use 1–128 letters, digits or underscores. Start with a letter or underscore and avoid the GITHUB_ prefix.";
  const current = list.items.find((row) => row.name === change.name.toUpperCase());
  if (change.operation === "Create" && current)
    return "That name already exists. Choose another name or cancel and select Replace.";
  if (change.operation === "Create" && list.items.length >= 100)
    return "This scope already holds 100 secrets.";
  if (
    list.environment !== change.environment ||
    (list.version ?? current?.version ?? 0) !== change.version ||
    (change.operation !== "Create" && !current)
  )
    return "This change is out of date. Cancel and review the current version.";
  return null;
}

export function receipt(
  change: Change,
): z.ZodType<{ name: string; version?: number; deleted?: true }> {
  const name = z.literal(change.name);
  const version = id.refine((v) => v > change.version);
  const deleted = z.literal(true);
  if (change.environment === null)
    return change.operation === "Delete"
      ? z.strictObject({ name, deleted })
      : z.strictObject({ name, version });
  const fields = { name, environment: z.literal(change.environment), version };
  return change.operation === "Delete"
    ? z.strictObject({ ...fields, deleted })
    : z.strictObject(fields);
}

export function secureOrigin({ protocol, hostname }: Pick<Location, "protocol" | "hostname">) {
  return (
    protocol === "https:" ||
    (protocol === "http:" && ["127.0.0.1", "localhost", "[::1]"].includes(hostname))
  );
}

export async function readValue(input: string | File) {
  if (typeof input === "string") return validValue(input) ? input : null;
  if (!input.size || input.size > 49152) return null;
  try {
    // Preserve even a leading UTF-8 BOM, CRLF and the final newline.
    const value = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(
      await input.arrayBuffer(),
    );
    return validValue(value) ? value : null;
  } catch {
    return null;
  }
}
