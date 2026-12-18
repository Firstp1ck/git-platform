import { z } from "zod";
import { id, type Failure, type Repo } from "./api";
import { expired, type Artifact } from "./action-artifacts";
import type { Run } from "./action-runs";
import { releases } from "./distribution";

export const assetReceipt = z.strictObject({ id });
export type ReleasePage = z.infer<typeof releases>;
export type Target = {
  artifact: Artifact;
  release: ReleasePage["items"][number];
  visibility: Repo["visibility"];
};

export function eligible(run: Run, row: Artifact) {
  return (
    run.status === "succeeded" &&
    row.attempt_number <= run.attempt_count &&
    row.job_status === "succeeded" &&
    row.promotable &&
    !expired(row)
  );
}

export function matching(page: ReleasePage, before: number | null, commit: string) {
  let bound = before;
  for (const row of page.items) {
    if (row.source.kind !== "tag" || (bound !== null && row.id >= bound)) return;
    bound = row.id;
  }
  if (page.next !== null && (!page.items.length || page.next !== bound)) return;
  return page.items.filter((row) => row.source.commit === commit);
}

export function promotionBody({ artifact, release, visibility }: Target, request_id: string) {
  return {
    release_id: String(release.id),
    filename: artifact.name,
    sha256: artifact.sha256,
    visibility,
    request_id,
  };
}

export function refusal(error: Failure) {
  switch (error.code) {
    case "visibility_changed":
      return "Repository visibility changed. Review the audience again.";
    case "source_mismatch":
      return "The release does not point at the tested commit.";
    case "publication_exists":
      return "This filename is already reserved on the release.";
    case "artifact_not_promotable":
    case "artifact_expired":
      return "This output expired or is no longer eligible.";
    case "artifact_name_unsupported":
    case "artifact_changed":
    case "digest_mismatch":
      return "Check the artifact filename and digest.";
    case "csrf_failed":
      return "The session check failed. Check your session before continuing.";
    case "recovery_required":
      return "The server is settling a previous change. Try again later.";
    case "request_id_conflict":
      return "The request ID was already used. Check the release.";
    default:
      return error.status === 404
        ? "Check server support and the run, artifact and release IDs."
        : "Check your access and refresh the review before trying again.";
  }
}
