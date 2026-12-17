import { useContext, useEffect, useRef, useState, type RefObject } from "react";
import { Link } from "react-router";
import { CircleCheck, TriangleAlert } from "lucide-react";
import { Access, Failure, request } from "./api";
import {
  approvalBody,
  explainApproval,
  fingerprintChanged,
  ineligible,
  keepsAttempt,
  receiptFor,
  type ApprovalTarget,
} from "./action-approval";
import type { PreviewReport } from "./action-preview";
import type { Policy } from "./action-policy";
import { CopyValue, Loading } from "./ui";

export type ApprovalSlot =
  | { phase: "pending"; target: ApprovalTarget; requestId: string }
  | { phase: "uncertain"; target: ApprovalTarget; requestId: string; message: string }
  | { phase: "failed"; target: ApprovalTarget; message: string }
  | { phase: "done"; target: ApprovalTarget; receipt: Policy };

export type Approval = {
  slot: ApprovalSlot | null;
  /** Pending or uncertain: the draft, the form and leaving the page stay guarded. */
  locked: boolean;
  submit: (target: ApprovalTarget) => void;
  retry: () => void;
  clear: () => void;
};

/**
 * Owner-scoped approval state for the Actions list.
 *
 * PreviewWorkflow unmounts during every permission check, so the request and
 * its outcome live here and survive routine rechecks. A confirmed loss of
 * ownership, another account or leaving the list disposes of them, and any
 * reply that arrives afterwards is ignored. Nothing is stored in the browser.
 */
export function useApproval({
  root,
  denied,
  refresh,
  writer: shared,
}: {
  root: string;
  denied: boolean;
  refresh: () => void;
  /** Shared with other policy writes on the page so only one is ever in flight. */
  writer?: RefObject<string | null>;
}): Approval {
  const { csrf, fail, user } = useContext(Access);
  const [saved, setSaved] = useState<{ user: string | null; slot: ApprovalSlot | null }>({
    user,
    slot: null,
  });
  const slot = saved.user === user ? saved.slot : null;
  const scope = useRef(Symbol());
  const own = useRef<string | null>(null);
  const writer = shared ?? own;
  function release() {
    if (writer.current === "approve") writer.current = null;
  }
  useEffect(() => {
    if (!denied) return;
    scope.current = Symbol();
    release();
    setSaved({ user, slot: null });
  }, [denied, user]);
  useEffect(() => {
    scope.current = Symbol();
    release();
    return () => {
      scope.current = Symbol();
      release();
    };
  }, [user, root]);

  async function send(target: ApprovalTarget, requestId: string, retry: boolean) {
    if (denied || !user || writer.current) return;
    const current = scope.current;
    writer.current = "approve";
    setSaved({ user, slot: { phase: "pending", target, requestId } });
    try {
      const receipt = await request(root + "/actions/approve", receiptFor(target, user), {
        post: approvalBody(target, requestId),
        csrf,
      });
      if (scope.current !== current) return;
      setSaved({ user, slot: { phase: "done", target, receipt } });
      // A replayed receipt can describe an approval that a later change replaced.
      refresh();
    } catch (error) {
      if (scope.current !== current) return;
      if (!(error instanceof Failure)) throw error;
      const message = explainApproval(error);
      setSaved({
        user,
        slot: keepsAttempt(error, retry)
          ? { phase: "uncertain", target, requestId, message }
          : { phase: "failed", target, message },
      });
      fail(error);
    } finally {
      if (scope.current === current) release();
    }
  }

  return {
    slot,
    locked: slot?.phase === "pending" || slot?.phase === "uncertain",
    submit(target) {
      if (slot && slot.phase !== "done" && slot.phase !== "failed") return;
      if (!crypto.randomUUID) {
        setSaved({
          user,
          slot: {
            phase: "failed",
            target,
            message: "Open this site over HTTPS or on loopback before approving workflows.",
          },
        });
        return;
      }
      void send(target, crypto.randomUUID(), false);
    },
    retry() {
      if (slot?.phase === "uncertain") void send(slot.target, slot.requestId, true);
    },
    clear() {
      if (slot?.phase === "done" || slot?.phase === "failed") setSaved({ user, slot: null });
    },
  };
}

/**
 * The approval action shown beside an eligible preview, with its confirmation.
 *
 * Opening and cancelling the confirmation send nothing. Only the confirm
 * button submits, and the parent discards the confirmation on any edit.
 * `blocked` keeps the confirm button inert while another policy write on the
 * page, such as a disablement, is pending or uncertain.
 */
export function ApprovalOffer({
  report,
  root,
  confirming,
  setConfirming,
  blocked = false,
  onConfirm,
}: {
  report: PreviewReport;
  root: string;
  confirming: boolean;
  setConfirming: (open: boolean) => void;
  blocked?: boolean;
  onConfirm: () => void;
}) {
  const trigger = useRef<HTMLButtonElement>(null);
  const cancel = useRef<HTMLButtonElement>(null);
  const opened = useRef(false);
  useEffect(() => {
    if (confirming) cancel.current?.focus();
    else if (opened.current) trigger.current?.focus();
    opened.current = confirming;
  }, [confirming]);
  const reason = ineligible(report);
  const current = report.current_policy;
  if (reason === "status")
    return (
      <p className="hint approval-offer">
        Only a valid workflow can be approved. Fix the diagnostics and validate again.
      </p>
    );
  if (reason === "matched" && current)
    return (
      <p className="approval-offer approval-matched row" role="status">
        <CircleCheck aria-hidden="true" />
        <span>
          Already approved.{" "}
          <Link to={root + "/actions/" + current.id}>
            Version {current.version} · Policy #{current.id}
          </Link>{" "}
          records this fingerprint, so there is nothing new to approve.
        </span>
      </p>
    );
  const version = current?.version ?? 0;
  const next = version + 1;
  return (
    <div className="approval-offer stack">
      {!confirming ? (
        <div className="row">
          <button
            ref={trigger}
            type="button"
            className="primary"
            onClick={() => setConfirming(true)}
          >
            Approve workflow
          </button>
          <span className="hint">You confirm the commit and version on the next step.</span>
        </div>
      ) : (
        <section
          id="approval-confirm"
          className="approval-confirm stack"
          aria-labelledby="approval-confirm-title"
          onKeyDown={(event) => {
            if (event.key === "Escape") {
              event.stopPropagation();
              setConfirming(false);
            }
          }}
        >
          <h3 id="approval-confirm-title">Approve this commit?</h3>
          <dl className="facts">
            <dt>Workflow path</dt>
            <dd>
              <code className="policy-path">{report.path}</code>
            </dd>
            <dt>Commit</dt>
            <dd>
              <CopyValue label="commit to approve" value={report.source_commit} />
            </dd>
            <dt>Expected version</dt>
            <dd>
              {current
                ? `Version ${version} · Policy #${current.id} (${current.enabled ? "approved" : "disabled"})`
                : "0, no policy yet"}
            </dd>
            <dt>Records</dt>
            <dd>Version {next}, enabled</dd>
          </dl>
          <ul className="approval-consequences">
            <li>
              {!current
                ? "This is the first approval for this path."
                : current.enabled
                  ? `It replaces policy #${current.id}. Pending runs of earlier revisions of this path are invalidated.`
                  : `It enables the path again after policy #${current.id} disabled it.`}
            </li>
            <li>
              Approval uses this commit even if the branch has moved since the preview. The server
              validates it again and resolves action pins again, so compare the recorded fingerprint
              with this preview.
            </li>
            <li>Approval starts no run and does not show that a runner is available.</li>
          </ul>
          {blocked && <p className="hint">Wait for the disablement result before approving.</p>}
          <div className="row">
            <button ref={cancel} type="button" onClick={() => setConfirming(false)}>
              Cancel
            </button>
            <button
              type="button"
              className="primary"
              aria-disabled={blocked || undefined}
              onClick={() => {
                if (!blocked) onConfirm();
              }}
            >
              Confirm approval
            </button>
          </div>
        </section>
      )}
    </div>
  );
}

/** The state of a submitted approval, kept until the owner validates again. */
export function ApprovalStatus({
  approval,
  root,
  revalidate,
}: {
  approval: Approval & { slot: ApprovalSlot };
  root: string;
  revalidate: () => void;
}) {
  const { slot } = approval;
  const panel = useRef<HTMLElement>(null);
  useEffect(() => {
    // Follow the action that changed the phase, but never pull focus away from
    // a control elsewhere, such as Refresh, when a recheck remounts the preview.
    const active = document.activeElement;
    const preview = panel.current?.closest(".action-preview");
    if (!active || active === document.body || preview?.contains(active)) panel.current?.focus();
  }, [slot.phase]);
  const { target } = slot;
  return (
    <section
      ref={panel}
      tabIndex={-1}
      className={"approval-status stack approval-phase-" + slot.phase}
      aria-labelledby="approval-status-title"
    >
      <h3 id="approval-status-title">
        {slot.phase === "pending"
          ? "Approving workflow"
          : slot.phase === "uncertain"
            ? "Approval result unknown"
            : slot.phase === "failed"
              ? "Approval not recorded"
              : "Approval recorded"}
      </h3>
      <p className="subtle">
        <code className="policy-path">{target.path}</code> at commit{" "}
        <code className="policy-path">{target.ref}</code>, expected version {target.version}.
      </p>
      {slot.phase === "pending" && <Loading>Approving workflow</Loading>}
      {slot.phase === "uncertain" && (
        <>
          <div className="problem row" role="alert">
            <TriangleAlert />
            <span>{slot.message}</span>
          </div>
          <p className="notice">
            Retry sends the same request ID, so the server returns the original result instead of
            recording a second version. <CopyValue value={slot.requestId} label="request ID" />
          </p>
          <div className="row">
            <button type="button" className="primary" onClick={approval.retry}>
              Retry approval
            </button>
          </div>
        </>
      )}
      {slot.phase === "failed" && (
        <>
          <div className="problem row" role="alert">
            <TriangleAlert />
            <span>{slot.message}</span>
          </div>
          <div className="row">
            <button type="button" className="primary" onClick={revalidate}>
              Validate again
            </button>
          </div>
        </>
      )}
      {slot.phase === "done" && <Receipt target={target} receipt={slot.receipt} root={root} />}
      {slot.phase === "done" && (
        <div className="row">
          <button type="button" onClick={approval.clear}>
            Done
          </button>
        </div>
      )}
    </section>
  );
}

function Receipt({
  target,
  receipt,
  root,
}: {
  target: ApprovalTarget;
  receipt: Policy;
  root: string;
}) {
  const changed = fingerprintChanged(target, receipt);
  const revision = root + "/actions/" + receipt.id;
  return (
    <>
      <p className="approval-done row" role="status">
        <CircleCheck aria-hidden="true" />
        <span>
          The server recorded{" "}
          <Link to={revision}>
            Version {receipt.version} · Policy #{receipt.id}
          </Link>{" "}
          for this commit. A later change may have replaced this version. Check the policy list for
          the current version. No run was started.
        </span>
      </p>
      {changed && (
        <div className="notice approval-changed stack tight" role="status">
          <strong className="row">
            <TriangleAlert aria-hidden="true" />
            The recorded fingerprint differs from the preview.
          </strong>
          <span>
            The approval was recorded. The server resolved the action pins again and found a
            different result. <Link to={revision}>Review the recorded pins</Link> before relying on
            this approval.
          </span>
        </div>
      )}
      <dl className="facts">
        <dt>Recorded fingerprint</dt>
        <dd>
          <CopyValue label="recorded approval fingerprint" value={receipt.approval_fingerprint} />
        </dd>
        {changed && (
          <>
            <dt>Preview fingerprint</dt>
            <dd>
              <CopyValue
                label="reviewed preview fingerprint"
                value={target.report.approval_fingerprint}
              />
            </dd>
          </>
        )}
        <dt>Recorded commit</dt>
        <dd>
          <CopyValue label="recorded commit" value={receipt.source_commit} />
        </dd>
      </dl>
    </>
  );
}
