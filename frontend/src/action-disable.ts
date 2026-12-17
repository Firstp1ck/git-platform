import { policy, type PolicySummary } from "./action-policy";
import type { Failure } from "./api";

/**
 * The latest enabled revision one disable request names, captured from a single
 * list row when the owner opens the confirmation.
 *
 * Policy revisions are immutable, so the ID fixes every other field. A retry
 * reuses this target and never follows a newer row in a refreshed list.
 */
export type DisableTarget = Pick<
  PolicySummary,
  | "id"
  | "path"
  | "version"
  | "source_commit"
  | "approval_fingerprint"
  | "root_sha256"
  | "graph_sha256"
>;

/** Only an enabled latest row can be disabled; callers pass rows from the latest-per-path list. */
export function disableTarget(row: PolicySummary): DisableTarget {
  if (!row.enabled) throw new Error("A disabled revision cannot be disabled again.");
  const { id, path, version, source_commit, approval_fingerprint, root_sha256, graph_sha256 } = row;
  return { id, path, version, source_commit, approval_fingerprint, root_sha256, graph_sha256 };
}

/** The route for one target. The policy ID travels in the path, never in the body. */
export function disablePath(root: string, target: DisableTarget) {
  return root + "/actions/" + target.id + "/disable";
}

/** The exact disable body. A retry rebuilds it from the same request ID. */
export function disableBody(requestId: string) {
  return { request_id: requestId };
}

/**
 * The receipt schema for one disable request.
 *
 * definitions.disable appends exactly one disabled revision at version + 1 for
 * the same path. It copies the definition and fingerprint of the target, so the
 * commit and digests stay the same, and it records the signed-in owner. The
 * new revision has a higher ID. Mirrors written() in cli/gp_actions.py, which
 * cannot know the target version, and checks more because the web has the row.
 */
export function disabledReceiptFor(target: DisableTarget, user: string) {
  return policy.refine(
    (row) =>
      !row.enabled &&
      row.id > target.id &&
      row.version === target.version + 1 &&
      row.path === target.path &&
      row.source_commit === target.source_commit &&
      row.approval_fingerprint === target.approval_fingerprint &&
      row.root_sha256 === target.root_sha256 &&
      row.graph_sha256 === target.graph_sha256 &&
      row.author === user,
  );
}

/** Codes after which the list no longer shows what the server holds for this path. */
export function staleTarget(error: Failure) {
  return error.code === "actions_policy_changed" || error.code === "actions_policy_disabled";
}

/** Guidance for a disable request the server refused or did not confirm. */
export function explainDisable(error: Failure, target: DisableTarget, retry = false) {
  const name = "policy #" + target.id;
  if (error.uncertain)
    return error.code === "bad_response"
      ? "The reply did not confirm that " +
          name +
          " was disabled. It may or may not have been recorded."
      : error.message + " The disablement may or may not have been recorded.";
  switch (error.code) {
    case "actions_policy_changed":
      return (
        "A newer version replaced " +
        name +
        " for this path, so nothing was disabled. Check the refreshed list and select the latest version again."
      );
    case "actions_policy_disabled":
      return (
        "The server reports that " +
        name +
        " is already disabled, so nothing new was recorded. Check the refreshed list."
      );
    case "request_id_conflict":
      return "The server already used this request ID for a different request, so this attempt recorded nothing. Check the policy list before selecting the workflow again.";
    case "not_found":
      return (
        "The server could not find " +
        name +
        ", or it cannot disable workflows from the web. Nothing was recorded."
      );
    case "invalid_input":
      return "The server refused the request. Nothing was recorded. Select the workflow again.";
    case "forbidden":
      return "Only the repository owner can disable workflows. Access is being checked again.";
    case "auth_required":
      return "Your session ended. Sign in again, then select the workflow again.";
    case "csrf_failed":
      return retry
        ? "The session check failed. Retry after the session refreshes to recover the original result."
        : "The session check failed. Select the workflow again after the session refreshes.";
    default:
      return error.message;
  }
}
