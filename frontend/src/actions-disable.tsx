import { useContext, useEffect, useRef, useState, type RefObject } from "react";
import { Link } from "react-router";
import { CircleCheck, TriangleAlert } from "lucide-react";
import { Access, Failure, request } from "./api";
import { keepsAttempt } from "./action-approval";
import {
  disableBody,
  disablePath,
  disabledReceiptFor,
  explainDisable,
  staleTarget,
  type DisableTarget,
} from "./action-disable";
import type { Policy } from "./action-policy";
import { CopyValue, Loading } from "./ui";

export type DisableSlot =
  | { phase: "pending"; target: DisableTarget; requestId: string }
  | { phase: "uncertain"; target: DisableTarget; requestId: string; message: string }
  | { phase: "failed"; target: DisableTarget; message: string }
  | { phase: "done"; target: DisableTarget; receipt: Policy };

export type Disablement = {
  slot: DisableSlot | null;
  /** Pending or uncertain: other policy writes and leaving the page stay guarded. */
  locked: boolean;
  submit: (target: DisableTarget) => void;
  retry: () => void;
  clear: () => void;
};

/**
 * Owner-scoped disable state for the Actions list.
 *
 * It follows useApproval: the request and its outcome survive routine
 * permission checks, while a confirmed loss of ownership, another account or
 * leaving the list disposes of them and ignores any later reply. `writer` is
 * shared with the approval so only one policy write is ever in flight, and
 * `settled` lets the list discard previews compared against an older policy.
 */
export function useDisable({
  root,
  denied,
  refresh,
  writer,
  settled,
}: {
  root: string;
  denied: boolean;
  refresh: () => void;
  writer: RefObject<string | null>;
  settled: () => void;
}): Disablement {
  const { csrf, fail, user } = useContext(Access);
  const [saved, setSaved] = useState<{ user: string | null; slot: DisableSlot | null }>({
    user,
    slot: null,
  });
  const slot = saved.user === user ? saved.slot : null;
  const scope = useRef(Symbol());
  function release() {
    if (writer.current === "disable") writer.current = null;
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

  async function send(target: DisableTarget, requestId: string, retry: boolean) {
    if (denied || !user || writer.current) return;
    const current = scope.current;
    writer.current = "disable";
    setSaved({ user, slot: { phase: "pending", target, requestId } });
    settled();
    try {
      const receipt = await request(disablePath(root, target), disabledReceiptFor(target, user), {
        post: disableBody(requestId),
        csrf,
      });
      if (scope.current !== current) return;
      setSaved({ user, slot: { phase: "done", target, receipt } });
      settled();
      // A replayed receipt can describe a revision that a later approval replaced.
      refresh();
    } catch (error) {
      if (scope.current !== current) return;
      if (!(error instanceof Failure)) throw error;
      const message = explainDisable(error, target);
      setSaved({
        user,
        slot: keepsAttempt(error, retry)
          ? { phase: "uncertain", target, requestId, message }
          : { phase: "failed", target, message },
      });
      settled();
      if (staleTarget(error)) refresh();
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
            message: "Open this site over HTTPS or on loopback before disabling workflows.",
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
 * The disable action on one enabled latest row, with its confirmation.
 *
 * Opening and cancelling send nothing; only the confirm button submits the
 * target captured when the confirmation opened. `blocked` keeps the action
 * visible but inert while another policy write is pending or uncertain.
 */
export function DisableOffer({
  target,
  confirming,
  setConfirming,
  blocked,
  onConfirm,
}: {
  target: DisableTarget;
  confirming: boolean;
  setConfirming: (open: boolean) => void;
  blocked: boolean;
  onConfirm: () => void;
}) {
  const trigger = useRef<HTMLButtonElement>(null);
  const cancel = useRef<HTMLButtonElement>(null);
  const opened = useRef(false);
  useEffect(() => {
    if (confirming) cancel.current?.focus();
    // Another confirmation or the status panel may have taken focus already.
    else if (
      opened.current &&
      (!document.activeElement || document.activeElement === document.body)
    )
      trigger.current?.focus();
    opened.current = confirming;
  }, [confirming]);
  const titleId = "disable-confirm-title-" + target.id;
  if (!confirming)
    return (
      <div className="disable-offer">
        <button
          ref={trigger}
          type="button"
          aria-disabled={blocked || undefined}
          aria-label={"Disable workflow " + target.path}
          onClick={() => {
            if (!blocked) setConfirming(true);
          }}
        >
          Disable workflow
        </button>
      </div>
    );
  return (
    <section
      className="disable-confirm approval-confirm stack"
      aria-labelledby={titleId}
      onKeyDown={(event) => {
        if (event.key === "Escape") {
          event.stopPropagation();
          setConfirming(false);
        }
      }}
    >
      <h3 id={titleId}>Disable this workflow?</h3>
      <dl className="facts">
        <dt>Workflow path</dt>
        <dd>
          <code className="policy-path">{target.path}</code>
        </dd>
        <dt>Disables</dt>
        <dd>
          Version {target.version} · Policy #{target.id}
        </dd>
        <dt>Commit</dt>
        <dd>
          <CopyValue label="commit to disable" value={target.source_commit} />
        </dd>
        <dt>Records</dt>
        <dd>Version {target.version + 1}, disabled</dd>
      </dl>
      <ul className="approval-consequences">
        <li>
          Disabling records a new disabled revision. Policy #{target.id} stays in the history
          unchanged.
        </li>
        <li>Pending and waiting runs of this path are invalidated and will not start.</li>
        <li>
          Runs that already started may keep running. Cancel them from Runs if they must stop.
        </li>
        <li>Approving a reviewed commit later enables the path again.</li>
      </ul>
      {blocked && (
        <p className="hint">Wait for the other policy change to finish before disabling.</p>
      )}
      <div className="row">
        <button ref={cancel} type="button" onClick={() => setConfirming(false)}>
          Cancel
        </button>
        <button
          type="button"
          className="danger"
          aria-disabled={blocked || undefined}
          onClick={() => {
            if (!blocked) onConfirm();
          }}
        >
          Confirm disable
        </button>
      </div>
    </section>
  );
}

/** The state of a submitted disablement, kept until the owner dismisses it. */
export function DisableStatus({
  disablement,
  root,
}: {
  disablement: Disablement & { slot: DisableSlot };
  root: string;
}) {
  const { slot } = disablement;
  const panel = useRef<HTMLElement>(null);
  useEffect(() => {
    // Follow the action that changed the phase, but never pull focus from a
    // control elsewhere, such as Refresh or a preview field, after a remount.
    const active = document.activeElement;
    const list = panel.current?.closest(".action-policies");
    const own =
      !active ||
      active === document.body ||
      panel.current?.contains(active) ||
      (list?.querySelector(".action-policy-rows")?.contains(active) ?? false);
    if (own) panel.current?.focus();
  }, [slot.phase]);
  const { target } = slot;
  return (
    <section
      ref={panel}
      tabIndex={-1}
      className={"approval-status disable-status stack approval-phase-" + slot.phase}
      aria-labelledby="disable-status-title"
    >
      <h2 id="disable-status-title">
        {slot.phase === "pending"
          ? "Disabling workflow"
          : slot.phase === "uncertain"
            ? "Disablement result unknown"
            : slot.phase === "failed"
              ? "Workflow not disabled"
              : "Workflow disabled"}
      </h2>
      <p className="subtle">
        <code className="policy-path">{target.path}</code>, version {target.version} · policy #
        {target.id} at commit <code className="policy-path">{target.source_commit}</code>.
      </p>
      {slot.phase === "pending" && <Loading>Disabling workflow</Loading>}
      {slot.phase === "uncertain" && (
        <>
          <div className="problem row" role="alert">
            <TriangleAlert />
            <span>{slot.message}</span>
          </div>
          <p className="notice">
            Retry sends the same request ID for policy #{target.id}, so the server returns the
            original result instead of recording a second version. It never targets a newer version.{" "}
            <CopyValue value={slot.requestId} label="disable request ID" />
          </p>
          <div className="row">
            <button type="button" className="primary" onClick={disablement.retry}>
              Retry disable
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
            <button type="button" onClick={disablement.clear}>
              Dismiss
            </button>
          </div>
        </>
      )}
      {slot.phase === "done" && (
        <>
          <p className="approval-done row" role="status">
            <CircleCheck aria-hidden="true" />
            <span>
              The server recorded{" "}
              <Link to={root + "/actions/" + slot.receipt.id}>
                Version {slot.receipt.version} · Policy #{slot.receipt.id}
              </Link>
              , which disables this path. A later change may have replaced this version. Check the
              policy list for the current version. Runs that already started are not stopped.
            </span>
          </p>
          <div className="row">
            <button type="button" onClick={disablement.clear}>
              Done
            </button>
          </div>
        </>
      )}
    </section>
  );
}
