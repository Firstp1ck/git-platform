import { z } from "zod";
import { id } from "./api";
import { validJob, wellFormed } from "./action-requirements";
import { jobStatuses } from "./action-runs";
import { filename } from "./distribution";

// Actions names follow artifact_store._check_name, including Python's Unicode
// whitespace and code point rules. Release filenames have a narrower alphabet.
const artifactName = z
  .string()
  .refine(
    (value) =>
      value.length > 0 &&
      Array.from(value).length <= 120 &&
      wellFormed(value) &&
      !/["*/:<>?\\|\x00-\x1f\x7f]/.test(value) &&
      !/^\p{White_Space}|\p{White_Space}$/u.test(value),
  );
const expiry = z.string().refine((value) => {
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)$/.test(value)) return false;
  const time = Date.parse(value);
  return Number.isFinite(time) && new Date(time).toISOString().slice(0, 19) === value.slice(0, 19);
});
const artifact = z
  .strictObject({
    id,
    name: artifactName,
    size: id.max(8 * 1024 * 1024),
    sha256: z.string().regex(/^[a-f0-9]{64}$/),
    attempt_number: id,
    job: z.string().refine(validJob),
    job_status: z.enum(jobStatuses),
    expires_at: expiry,
    expired: z.boolean(),
    promotable: z.boolean(),
  })
  .refine(
    (row) =>
      !row.promotable ||
      (!row.expired && row.job_status === "succeeded" && filename.test(row.name)),
  );
export type Artifact = z.infer<typeof artifact>;

export const runArtifacts = z.strictObject({ items: z.array(artifact) }).refine(({ items }) => {
  const ids = new Set<number>();
  let previous: Artifact | undefined;
  for (const row of items) {
    if (
      ids.has(row.id) ||
      (previous &&
        (row.attempt_number > previous.attempt_number ||
          (row.attempt_number === previous.attempt_number && row.id > previous.id)))
    )
      return false;
    ids.add(row.id);
    previous = row;
  }
  return true;
});

export function expired(row: Artifact) {
  return row.expired || Date.parse(row.expires_at) <= Date.now();
}

export function matches(row: Artifact, current: Artifact) {
  return (
    row.id === current.id &&
    row.name === current.name &&
    row.size === current.size &&
    row.sha256 === current.sha256 &&
    row.attempt_number === current.attempt_number &&
    row.job === current.job &&
    row.job_status === current.job_status &&
    row.expires_at === current.expires_at &&
    row.promotable === current.promotable
  );
}
