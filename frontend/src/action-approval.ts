import { policy, type Policy } from "./action-policy";
import type { PreviewReport } from "./action-preview";
import type { Failure } from "./api";

/**
 * Everything one approval request needs, captured from a single preview.
 *
 * The request uses the resolved commit, never the branch the owner typed, so a
 * branch that moves after the preview cannot change what is approved.
 */
export type ApprovalTarget = {
  report: PreviewReport;
  requested: string;
  path: string;
  ref: string;
  version: string;
  currentId: number | null;
};

/** Why a preview offers no approval, or null when the owner may approve it. */
export function ineligible(report: PreviewReport): "status" | "matched" | null {
  if (report.status !== "valid") return "status";
  return report.current_policy?.matches_active_approval ? "matched" : null;
}

/** The approval target for an eligible preview. Callers check `ineligible` first. */
export function approvalTarget(report: PreviewReport, requested: string): ApprovalTarget {
  if (ineligible(report)) throw new Error("This preview cannot be approved.");
  return {
    report,
    requested,
    path: report.path,
    ref: report.source_commit,
    // A disabled policy still owns the version number; zero means no policy yet.
    version: String(report.current_policy?.version ?? 0),
    currentId: report.current_policy?.id ?? null,
  };
}

/** The exact approval body. A retry rebuilds it from the same target and request ID. */
export function approvalBody(target: ApprovalTarget, requestId: string) {
  return { path: target.path, ref: target.ref, version: target.version, request_id: requestId };
}

/**
 * The receipt schema for one approval request.
 *
 * Mirrors written() in cli/gp_actions.py and adds the actor and policy ID. The
 * server appends exactly one enabled revision at version + 1 for the requested
 * path and commit, authored by the signed-in owner, with an ID above the policy
 * the preview reported. Its fingerprint may differ because pins are resolved again.
 */
export function receiptFor(target: ApprovalTarget, user: string) {
  return policy.refine(
    (row) =>
      row.enabled &&
      row.path === target.path &&
      row.source_commit === target.ref &&
      row.author === user &&
      row.version === Number(target.version) + 1 &&
      (target.currentId === null || row.id > target.currentId),
  );
}

/** True when the server recorded a different fingerprint from the reviewed preview. */
export function fingerprintChanged(target: ApprovalTarget, receipt: Policy) {
  return receipt.approval_fingerprint !== target.report.approval_fingerprint;
}

/**
 * Keeps the request ID for an explicit identical retry when the outcome is unknown.
 *
 * CSRF and throttle checks can block receipt lookup. Repository reconciliation
 * can also block the response after the server has found the saved receipt.
 */
export function keepsAttempt(error: Failure, retry: boolean) {
  return (
    error.uncertain ||
    (retry &&
      (error.code === "csrf_failed" || error.status === 429 || error.code === "recovery_required"))
  );
}

/** Guidance for an approval the server refused or did not confirm. */
export function explainApproval(error: Failure) {
  if (error.uncertain)
    return error.code === "bad_response"
      ? "The reply did not confirm this approval. It may or may not have been recorded."
      : error.message + " The approval may or may not have been recorded.";
  switch (error.code) {
    case "actions_policy_changed":
      return "The policy for this path changed after the preview. Validate again to review the current version before approving.";
    case "actions_invalid":
    case "actions_unsupported":
      return (
        "The server validated the commit again and found it " +
        error.code.slice("actions_".length) +
        ": " +
        error.message +
        " Validate again to review the diagnostics."
      );
    case "workflow_not_found":
      return error.message + " Validate again to check the path and commit.";
    case "request_id_conflict":
      return "The server already used this request ID for a different approval. Check the policy list, then validate again.";
    case "invalid_input":
      return "The server refused the approval fields. Validate again before approving.";
    case "not_found":
      return "This server cannot approve Actions workflows from the web. Nothing was recorded.";
    case "forbidden":
      return "Only the repository owner can approve workflows. Access is being checked again.";
    case "auth_required":
      return "Your session ended. Sign in again, then validate the workflow again.";
    case "csrf_failed":
      return "The session check failed. Validate again after the session refreshes.";
    default:
      return error.message;
  }
}
