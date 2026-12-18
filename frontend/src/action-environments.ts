import { z } from "zod";
import { id } from "./api";
import { compareText, wellFormed } from "./action-requirements";
import { validEnvironment } from "./action-variables";
import { slug } from "./routes";

const receiver = /^[a-z0-9][a-z0-9_-]{0,31}$/;
const policies = ["all", "protected", "selected"] as const;
const maxEnvironments = 100;

function validPattern(line: string) {
  return /^(branch|tag):[^\x00-\x1f\x7f[\\]{1,255}$/u.test(line) && wellFormed(line);
}

const environment = z
  .strictObject({
    name: z.string().refine(validEnvironment),
    version: id,
    reviewers: z
      .array(z.string())
      .max(6)
      .refine((names) =>
        names.every((name, i) =>
          name === "" ? !i || names[i - 1] === "" : slug.test(name) && (!i || names[i - 1]! < name),
        ),
      ),
    wait_timer: z.number().int().min(0).max(43200),
    branch_policy: z.enum(policies),
    patterns: z
      .array(z.string().refine(validPattern))
      .max(50)
      .refine((lines) => lines.every((line, i) => !i || compareText(lines[i - 1]!, line) < 0)),
    receiver: z.string().regex(receiver).nullable(),
    updated_by: z.string().regex(slug),
    updated_at: z
      .string()
      .regex(/^(?!0000)\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)$/)
      .refine(
        (s) =>
          Number.isFinite(Date.parse(s)) &&
          new Date(s).toISOString().slice(0, 19) === s.slice(0, 19),
      ),
  })
  .refine((row) =>
    row.branch_policy === "selected" ? row.patterns.length > 0 : row.patterns.length === 0,
  );

export type Environment = z.infer<typeof environment>;
export const environmentList = z.strictObject({
  items: z
    .array(environment)
    .max(maxEnvironments)
    .refine((items) =>
      items.every((item, i) => !i || items[i - 1]!.name.toLowerCase() < item.name.toLowerCase()),
    ),
});

// Both endpoints use the same serializer. A matching version alone cannot establish
// that the rules shown in the list are the ones about to be replaced.
function sameRules(a: Environment, b: Environment) {
  return (
    a.name === b.name &&
    a.version === b.version &&
    a.updated_by === b.updated_by &&
    a.updated_at === b.updated_at &&
    a.wait_timer === b.wait_timer &&
    a.branch_policy === b.branch_policy &&
    a.receiver === b.receiver &&
    a.reviewers.length === b.reviewers.length &&
    a.reviewers.every((name, i) => name === b.reviewers[i]) &&
    a.patterns.length === b.patterns.length &&
    a.patterns.every((line, i) => line === b.patterns[i])
  );
}

export function environmentDetail(item: Environment) {
  return environment.refine((row) => sameRules(row, item));
}

export type Draft = {
  original: Environment | null;
  name: string;
  reviewers: string;
  timer: string;
  policy: Environment["branch_policy"];
  patterns: string;
  binding: "keep" | "choose" | "clear";
  destination: string;
};

export function draftFor(original: Environment | null): Draft {
  return {
    original,
    name: original?.name ?? "",
    reviewers: original?.reviewers.map((name) => name || "[missing]").join(",") ?? "",
    timer: String(original?.wait_timer ?? 0),
    policy: original?.branch_policy ?? "all",
    patterns: original?.patterns.join("\n") ?? "",
    binding: "keep",
    destination: original?.receiver ?? "",
  };
}

export function problem(draft: Draft, items: Environment[]) {
  if (!validEnvironment(draft.name))
    return "Use 1–255 letters, digits, dots, hyphens or underscores. A name cannot contain only dots.";
  const current = items.find((item) => item.name.toLowerCase() === draft.name.toLowerCase());
  if (draft.original) {
    if (!current || !sameRules(draft.original, current))
      return "This draft is out of date. Discard it and inspect the current rules before editing again.";
  } else {
    if (current) return "That environment already exists. Inspect it to edit its rules.";
    if (items.length >= maxEnvironments) return "This repository already has 100 environments.";
  }
  const names = draft.reviewers ? draft.reviewers.split(",") : [];
  if (names.length > 6 || new Set(names).size !== names.length || names.some((n) => !slug.test(n)))
    return "Enter up to six distinct member usernames separated by commas without spaces. Replace or remove any missing reviewers.";
  if (!/^(0|[1-9]\d{0,4})$/.test(draft.timer) || Number(draft.timer) > 43200)
    return "Enter 0–43,200 whole minutes without leading zeros.";
  if (draft.policy === "selected") {
    const lines = draft.patterns.split("\n");
    if (
      lines.length > 50 ||
      lines.some((l) => !validPattern(l)) ||
      new Set(lines).size !== lines.length
    )
      return "Enter 1–50 distinct branch:glob or tag:glob lines. Each glob allows up to 255 characters. Avoid control characters, backslashes and opening brackets.";
  }
  if (draft.binding === "choose" && !receiver.test(draft.destination))
    return "Enter a destination name of 1–32 lowercase letters, digits, underscores or hyphens, starting with a letter or digit.";
  return null;
}

export type Change = { name: string; version: number; rules: ReturnType<typeof rulesFor> | null };
function rulesFor(draft: Draft) {
  return {
    reviewers: draft.reviewers,
    wait_timer: draft.timer,
    branch_policy: draft.policy,
    patterns: draft.policy === "selected" ? draft.patterns : "",
    ...(draft.binding === "keep"
      ? {}
      : { receiver: draft.binding === "choose" ? draft.destination : "" }),
  };
}
export function save(draft: Draft): Change {
  return { name: draft.name, version: draft.original?.version ?? 0, rules: rulesFor(draft) };
}
export function receipt(
  change: Change,
): z.ZodType<{ name: string; version?: number; deleted?: true }> {
  const name = z.literal(change.name);
  return change.rules
    ? z.strictObject({ name, version: id.refine((v) => v > change.version) })
    : z.strictObject({ name, deleted: z.literal(true) });
}
